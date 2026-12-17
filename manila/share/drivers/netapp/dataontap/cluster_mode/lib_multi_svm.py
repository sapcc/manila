# Copyright (c) 2015 Clinton Knight.  All rights reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.
"""
NetApp Data ONTAP cDOT multi-SVM storage driver library.

This library extends the abstract base library and completes the multi-SVM
functionality needed by the cDOT multi-SVM Manila driver.  This library
variant creates Data ONTAP storage virtual machines (i.e. 'vservers')
as needed to provision shares.
"""
import re
import threading
import time

from oslo_config import cfg
from oslo_log import log
from oslo_serialization import jsonutils
from oslo_utils import excutils
from oslo_utils import units
from oslo_utils import uuidutils

from manila.common import constants
from manila import exception
from manila.i18n import _
from manila.message import message_field
from manila.share.drivers.netapp.dataontap.client import api as netapp_api
from manila.share.drivers.netapp.dataontap.client import client_cmode
from manila.share.drivers.netapp.dataontap.client import client_cmode_rest
from manila.share.drivers.netapp.dataontap.cluster_mode import data_motion
from manila.share.drivers.netapp.dataontap.cluster_mode import lib_base
from manila.share.drivers.netapp.dataontap.cluster_mode.lib_base import Backup
from manila.share.drivers.netapp import utils as na_utils
from manila.share import share_types
from manila.share import utils as share_utils
from manila import utils


lib_multi_svm_opts = [
    cfg.BoolOpt('keep_share_server_on_failure',
                default=False,
                help='Whether share servers will '
                     'be deleted on failures.'),
]

CONF = cfg.CONF
CONF.register_opts(lib_multi_svm_opts)
LOG = log.getLogger(__name__)
SUPPORTED_NETWORK_TYPES = (None, 'flat', 'vlan')
SEGMENTED_NETWORK_TYPES = ('vlan',)
DEFAULT_MTU = 1500
SERVER_MIGRATE_SVM_DR = 'svm_dr'
SERVER_MIGRATE_SVM_MIGRATE = 'svm_migrate'
METADATA_VLAN = 'set_vlan'
METADATA_MTU = 'set_mtu'


class NetAppCmodeMultiSVMFileStorageLibrary(
        lib_base.NetAppCmodeFileStorageLibrary):

    def __init__(self, *args, **kwargs):
        super(NetAppCmodeMultiSVMFileStorageLibrary, self).__init__(
            *args, **kwargs)
        self._share_server_compatibility_cache = {}
        self._share_server_compatibility_cache_lock = threading.RLock()

    @na_utils.trace
    def check_for_setup_error(self, ensure=False):

        if self._have_cluster_creds:
            if self.configuration.netapp_vserver:
                msg = ('Vserver is specified in the configuration. This is '
                       'ignored when the driver is managing share servers.')
                LOG.warning(msg)

        else:  # only have vserver creds, which is an error in multi_svm mode
            msg = _('Cluster credentials must be specified in the '
                    'configuration when the driver is managing share servers.')
            raise exception.InvalidInput(reason=msg)

        # Ensure FlexGroup support
        aggr_list = self._client.list_non_root_aggregates()
        self._initialize_flexgroup_pools(set(aggr_list))

        # Ensure one or more aggregates are available.
        if (self.is_flexvol_pool_configured() and
                not self._find_matching_aggregates(aggregate_names=aggr_list)):
            msg = _('No aggregates are available for provisioning shares. '
                    'Ensure that the configuration option '
                    'netapp_aggregate_name_search_pattern is set correctly.')
            raise exception.NetAppException(msg)

        (super(NetAppCmodeMultiSVMFileStorageLibrary, self).
            check_for_setup_error(ensure))

    @na_utils.trace
    def _get_vserver(self, share_server=None, vserver_name=None,
                     backend_name=None):
        if share_server:
            backend_details = share_server.get('backend_details')
            vserver = backend_details.get(
                'vserver_name') if backend_details else None

            if not vserver:
                msg = _('Vserver name is absent in backend details. Please '
                        'check whether Vserver was created properly.')
                raise exception.VserverNotSpecified(msg)
        elif vserver_name:
            vserver = vserver_name
        else:
            msg = _('Share server or vserver name not provided')
            raise exception.InvalidInput(reason=msg)

        if backend_name:
            vserver_client = data_motion.get_client_for_backend(
                backend_name, vserver
            )
        else:
            vserver_client = self._get_api_client(vserver)

        if not vserver_client.vserver_exists(vserver):
            raise exception.VserverNotFound(vserver=vserver)

        return vserver, vserver_client

    def _get_ems_pool_info(self):
        return {
            'pools': {
                'vserver': None,
                'aggregates': self._find_matching_aggregates(),
                'flexgroup_aggregates': self._flexgroup_pools,
            },
        }

    @na_utils.trace
    def _handle_housekeeping_tasks(self):
        """Handle various cleanup activities."""
        self._client.prune_deleted_nfs_export_policies()
        self._client.prune_deleted_snapshots()
        self._client.prune_deleted_volumes()
        self._client.remove_unused_qos_policy_groups()

        (super(NetAppCmodeMultiSVMFileStorageLibrary, self).
            _handle_housekeeping_tasks())

    @na_utils.trace
    def _find_matching_aggregates(self, aggregate_names=None):
        """Find all aggregates match pattern."""

        if not self.is_flexvol_pool_configured():
            return []

        if not aggregate_names:
            aggregate_names = self._client.list_non_root_aggregates()

        pattern = self.configuration.netapp_aggregate_name_search_pattern
        return [aggr_name for aggr_name in aggregate_names
                if re.match(pattern, aggr_name)]

    @na_utils.trace
    def _set_network_with_metadata(self, network_info):
        """Set the subnet metadata information for network_info object."""

        for network in network_info:
            metadata = network.get('subnet_metadata')
            if not metadata:
                continue

            metadata_vlan = metadata.get(METADATA_VLAN)
            if not metadata_vlan:
                continue

            if int(metadata_vlan) > 4094 or int(metadata_vlan) < 1:
                msg = _(
                    'A segmentation ID %s was specified but is not valid for '
                    'a VLAN network type; the segmentation ID must be an '
                    'integer value in the range of [1,4094]')
                raise exception.NetworkBadConfigurationException(
                    reason=msg % metadata_vlan)

            if metadata.get(METADATA_MTU) is not None:
                try:
                    int(metadata.get(METADATA_MTU))
                except ValueError:
                    msg = _('Metadata network MTU must be an integer value.')
                    raise exception.NetworkBadConfigurationException(msg)

            network['network_type'] = 'vlan'
            network['segmentation_id'] = metadata_vlan
            for allocation in network['network_allocations']:
                allocation['network_type'] = 'vlan'
                allocation['segmentation_id'] = metadata_vlan
                allocation['mtu'] = int(metadata.get(METADATA_MTU) or
                                        allocation['mtu'])

    @na_utils.trace
    def setup_server(self, network_info, metadata=None):
        """Creates and configures new Vserver."""

        # only changes network_info if one of networks has metadata set.
        self._set_network_with_metadata(network_info)

        ports = {}
        server_id = network_info[0]['server_id']
        LOG.debug("Setting up server %s.", server_id)
        for network in network_info:
            for network_allocation in network['network_allocations']:
                ports[network_allocation['id']] = (
                    network_allocation['ip_address'])

        nfs_config = self._default_nfs_config
        if (self.is_nfs_config_supported and metadata and
                'share_type_id' in metadata):
            extra_specs = share_types.get_share_type_extra_specs(
                metadata['share_type_id'])
            self._check_nfs_config_extra_specs_validity(extra_specs)
            nfs_config = self._get_nfs_config_provisioning_options(extra_specs)

        vlan = network_info[0]['segmentation_id']

        @utils.synchronized('netapp-VLAN-%s' % vlan, external=True)
        def setup_server_with_lock():
            self._validate_network_type(network_info)

            # Before proceeding, make sure subnet configuration is valid
            self._validate_share_network_subnets(network_info)

            vserver_name = self._get_vserver_name(server_id)
            server_details = {
                'vserver_name': vserver_name,
                'ports': jsonutils.dumps(ports),
            }

            if self.is_nfs_config_supported:
                server_details['nfs_config'] = jsonutils.dumps(nfs_config)

            if self.configuration.netapp_restrict_lif_creation_per_ha_pair:
                self._check_data_lif_count_limit_reached_for_ha_pair(
                    self._client
                )
            try:
                self._create_vserver(vserver_name, network_info, metadata,
                                     nfs_config=nfs_config)
            except Exception as e:
                e.detail_data = {'server_details': server_details}
                raise

            if metadata.get('encryption_key_ref'):
                try:
                    self._create_barbican_kms_config_for_specified_vserver(
                        vserver_name, metadata)
                except Exception as e:
                    e.detail_data = {'server_details': server_details}
                    raise

            return server_details
        return setup_server_with_lock()

    @na_utils.trace
    def _check_nfs_config_extra_specs_validity(self, extra_specs):
        """Check if the nfs config extra_spec has valid values."""
        int_extra_specs = ['netapp:tcp_max_xfer_size',
                           'netapp:udp_max_xfer_size']
        for key in int_extra_specs:
            if key in extra_specs:
                self._check_if_extra_spec_is_positive(
                    extra_specs[key], key)

    @na_utils.trace
    def _check_if_extra_spec_is_positive(self, value, key):
        """Check if extra_spec has a valid positive int value."""
        if int(value) < 0:
            args = {'value': value, 'key': key}
            msg = _('Invalid value "%(value)s" for extra_spec "%(key)s" '
                    'used by share server setup.')
            raise exception.NetAppException(msg % args)

    @na_utils.trace
    def _get_nfs_config_provisioning_options(self, specs):
        """Return the nfs config provisioning option."""
        nfs_config = self.get_string_provisioning_options(
            specs, self.NFS_CONFIG_EXTRA_SPECS_MAP)

        # Changes the no set config to the default value
        for k, v in nfs_config.items():
            if v is None:
                nfs_config[k] = self._default_nfs_config[k]

        return nfs_config

    @na_utils.trace
    def _validate_network_type(self, network_info):
        """Raises exception if the segmentation type is incorrect."""
        unsupported_nets = [network for network in network_info
                            if network['network_type']
                            not in SUPPORTED_NETWORK_TYPES]

        if unsupported_nets:
            msg = _('The specified network type %s is unsupported by the '
                    'NetApp clustered Data ONTAP driver')
            raise exception.NetworkBadConfigurationException(
                reason=msg % unsupported_nets[0]['network_type'])

    @na_utils.trace
    def _get_vserver_name(self, server_id):
        return self.configuration.netapp_vserver_name_template % server_id

    @na_utils.trace
    def _validate_share_network_subnets(self, network_info):
        """Raises exception if subnet configuration isn't valid."""
        # Driver supports multiple subnets only if in the same network segment
        ref_vlan = network_info[0]['segmentation_id']
        if not all([network['segmentation_id'] == ref_vlan
                    for network in network_info]):
            msg = _("The specified network configuration isn't supported by "
                    "the NetApp clustered Data ONTAP driver. All subnets must "
                    "reside in the same network segment.")
            raise exception.NetworkBadConfigurationException(reason=msg)

    @na_utils.trace
    def _create_vserver(self, vserver_name, network_info, metadata=None,
                        nfs_config=None):
        """Creates Vserver with given parameters if it doesn't exist."""

        if self._client.vserver_exists(vserver_name):
            msg = _('Vserver %s already exists.')
            raise exception.NetAppException(msg % vserver_name)
        # NOTE(dviroel): check if this vserver will be a data protection server
        is_dp_destination = False
        if metadata and metadata.get('migration_destination') is True:
            is_dp_destination = True
            msg = _("Starting creation of a vserver with 'dp_destination' "
                    "subtype.")
            LOG.debug(msg)

        ipspace_name = self._get_or_create_ipspace(network_info[0])

        aggregate_names = self._find_matching_aggregates()
        if is_dp_destination:
            # Get Data ONTAP aggregate name as pool name.
            LOG.debug('Creating a new Vserver (%s) for data protection.',
                      vserver_name)
            self._client.create_vserver_dp_destination(
                vserver_name,
                aggregate_names,
                ipspace_name,
                self.configuration.netapp_delete_retention_hours,
                self.configuration.netapp_enable_logical_space_reporting)
            self._disable_vserver_web_services(vserver_name)
            # Set up port and broadcast domain for the current ipspace
            self._create_port_and_broadcast_domain(
                ipspace_name, network_info[0])
        else:
            LOG.debug('Vserver %s does not exist, creating.', vserver_name)
            aggr_set = set(aggregate_names).union(
                self._get_flexgroup_aggr_set())
            self._client.create_vserver(
                vserver_name,
                self.configuration.netapp_root_volume_aggregate,
                self.configuration.netapp_root_volume,
                aggr_set,
                ipspace_name,
                self.configuration.netapp_security_cert_expire_days,
                self.configuration.netapp_delete_retention_hours,
                self.configuration.netapp_enable_logical_space_reporting)

            vserver_client = self._get_api_client(vserver=vserver_name)

            security_services = network_info[0].get('security_services')
            try:
                self._disable_vserver_web_services(vserver_name)
                self._setup_network_for_vserver(
                    vserver_name, vserver_client, network_info, ipspace_name,
                    security_services=security_services, nfs_config=nfs_config)
            except Exception:
                with excutils.save_and_reraise_exception():
                    LOG.warning("Failed to configure Vserver.")
                    # NOTE(dviroel): At this point, the lock was already
                    # acquired by the caller of _create_vserver.
                    # NOTE(carthaca): keep debris for analysis in debug
                    if not (CONF.keep_share_server_on_failure or security_services):  # noqa: E501
                        self._delete_vserver(vserver_name,
                                             security_services=security_services,  # noqa: E501
                                             needs_lock=False)
                    # NOTE(carthaca): lifs need to be turned off to not provoke
                    # duplicate IPs
                    else:
                        lifs = vserver_client.get_network_interfaces()
                        for lif in lifs:
                            self._client.disable_network_interface(
                                vserver_name, lif['interface-name'])

    @na_utils.trace
    def _disable_vserver_web_services(self, vserver_name):
        try:
            client = self._client
            if self.configuration.netapp_use_legacy_client:
                client = self._get_rest_client()
            client.disable_vserver_web_services(vserver_name)
        except Exception:
            LOG.warning(
                "Failed to disable web services on Vserver %s; "
                "continuing share-server operations.",
                vserver_name, exc_info=True)

    @na_utils.trace
    def _create_barbican_kms_config_for_specified_vserver(self, vserver_name,
                                                          metadata):
        """Creates a Barbican KMS configuration for the specified vserver."""

        key_href = metadata.get('encryption_key_ref')
        config_name = "barbican_config_" + uuidutils.generate_uuid()
        keystone_auth_url = metadata.get('keystone_url')
        keystone_auth_token_path = self.configuration.safe_get(
            'netapp_identity_auth_token_path')
        keystone_url = keystone_auth_url + keystone_auth_token_path
        app_cred_id = metadata.get('application_credential_id')
        app_cred_secret = metadata.get('application_credential_secret')
        backend_name = share_utils.extract_host(metadata.get('request_host'),
                                                level='backend_name')
        try:
            rest_client = data_motion.get_client_for_backend(
                backend_name, vserver_name=None, force_rest_client=True)
        except exception.NetAppException:
            LOG.error("Failed to get REST client for backend %s. "
                      "Please ensure that REST is enabled in the cluster.",
                      backend_name)
            raise

        LOG.debug('Creating a Barbican KMS configuration for the vserver '
                  '%(vserver)s', {'vserver': vserver_name})
        rest_client.create_barbican_kms_config_for_specified_vserver(
            vserver_name, config_name,
            key_href, keystone_url,
            app_cred_id, app_cred_secret)

        LOG.debug('Getting the key store configuration uuid for the config '
                  '%(config)s', {'config': config_name})
        config_uuid = rest_client.get_key_store_config_uuid(config_name)

        LOG.debug('Enabling the key store configuration the config %(config)s',
                  {'config': config_name})
        rest_client.enable_key_store_config(config_uuid)

    def _setup_network_for_vserver(self, vserver_name, vserver_client,
                                   network_info, ipspace_name,
                                   enable_nfs=True, security_services=None,
                                   nfs_config=None):
        """Setup Vserver network configuration"""
        # segmentation_id and mtu are the same for all allocations and can be
        # extracted from the first index, as subnets were previously checked
        # at this point to ensure they are all in the same network segment and
        # consequently belongs to the same Neutron network (which holds L2
        # information).
        ref_subnet_allocation = network_info[0]['network_allocations'][0]
        vlan = ref_subnet_allocation['segmentation_id']
        mtu = ref_subnet_allocation['mtu'] or DEFAULT_MTU

        home_ports = {}
        nodes = self._client.list_cluster_nodes()
        for node in nodes:
            port = self._get_node_data_port(node)
            vlan_port_name = self._client.create_port_and_broadcast_domain(
                node, port, vlan, mtu, ipspace_name)
            home_ports[node] = vlan_port_name

        for network in network_info:
            self._create_vserver_lifs(vserver_name,
                                      vserver_client,
                                      network,
                                      ipspace_name,
                                      lif_home_ports=home_ports)

            self._create_vserver_routes(vserver_client, network)

        self._create_vserver_admin_lif(vserver_name,
                                       vserver_client,
                                       network_info[0],
                                       ipspace_name,
                                       lif_home_ports=home_ports)
        if enable_nfs:
            vserver_client.enable_nfs(
                self.configuration.netapp_enabled_share_protocols,
                nfs_config=nfs_config)

        if security_services:
            # LDAP goes through a forced-REST client (see commit message).
            ldap_client = None
            if self._security_services_contain_ldap(security_services):
                ldap_client = self._get_ldap_rest_client(vserver_name)
            self._client.setup_security_services(
                self._order_security_services(security_services),
                vserver_client,
                vserver_name,
                self.configuration.netapp_cifs_aes_encryption,
                ldap_client=ldap_client)

    @staticmethod
    def _order_security_services(security_services):
        """Return security services with active_directory first.

        An AD-domain LDAP bind needs the SVM domain-joined first, and the
        DB list order is not guaranteed.
        """
        def _rank(ss):
            try:
                return 0 if ss['type'].lower() == 'active_directory' else 1
            except (TypeError, KeyError, AttributeError):
                return 1
        return sorted(security_services, key=_rank)

    @staticmethod
    def _security_services_contain_ldap(security_services):
        """True if any security service is of type 'ldap'.

        Subscript access (not isinstance) so runtime DB objects match too.
        """
        for ss in security_services:
            try:
                if ss['type'].lower() == 'ldap':
                    return True
            except (TypeError, KeyError, AttributeError):
                continue
        return False

    def _get_valid_ipspace_name(self, network_id):
        """Get IPspace name according to network id."""
        return client_cmode.IPSPACE_PREFIX + network_id.replace('-', '_')

    @na_utils.trace
    def _get_or_create_ipspace(self, network_info, client=None):
        """If supported, create an IPspace for a new Vserver."""

        desired_client = client or self._client

        if not desired_client.features.IPSPACES:
            return None

        # A share-server replica destination arrives without network
        # allocations (LIFs are only created on promotion), so fall back to
        # the network_type from the network_info dict itself
        # when the allocations list is empty.
        allocations = network_info.get('network_allocations') or []
        network_type = (allocations[0]['network_type'] if allocations
                        else network_info.get('network_type'))
        if network_type not in SEGMENTED_NETWORK_TYPES:
            return client_cmode.DEFAULT_IPSPACE

        # NOTE(lseki): If there's already an ipspace created for the same VLAN
        # port, reuse it. It will be named after the previously created share
        # server's neutron subnet id.
        node_name = desired_client.list_cluster_nodes()[0]
        port = self._get_node_data_port(node_name)
        vlan = network_info['network_allocations'][0]['segmentation_id']
        ipspace_name = desired_client.get_ipspace_name_for_vlan_port(
            node_name, port, vlan)
        if ipspace_name and ipspace_name not in client_cmode.CLUSTER_IPSPACES:
            return ipspace_name

        # NOTE(cknight): Neutron needs cDOT IP spaces because it can provide
        # overlapping IP address ranges for different subnets.  That is not
        # believed to be an issue for any of Manila's other network plugins.
        ipspace_id = network_info.get('neutron_net_id')
        if not ipspace_id:
            return client_cmode.DEFAULT_IPSPACE

        ipspace_name = self._get_valid_ipspace_name(ipspace_id)
        desired_client.create_ipspace(ipspace_name)

        return ipspace_name

    @na_utils.trace
    def _create_vserver_lifs(self, vserver_name, vserver_client, network_info,
                             ipspace_name, lif_home_ports=None):
        """Create Vserver data logical interfaces (LIFs)."""
        # We can get node names directly from lif_home_ports in case
        # it was passed as parameter, otherwise a request to the cluster is
        nodes = (list(lif_home_ports.keys()) if lif_home_ports
                 else self._client.list_cluster_nodes())
        # required

        node_network_info = zip(nodes, network_info['network_allocations'])
        # Creating LIF per node
        for node_name, network_allocation in node_network_info:
            lif_home_port = (lif_home_ports[node_name] if
                             lif_home_ports else None)
            lif_name = self._get_lif_name(node_name, network_allocation)

            self._create_lif(vserver_client, vserver_name, ipspace_name,
                             node_name, lif_name, network_allocation,
                             lif_home_port=lif_home_port)

    @na_utils.trace
    def _create_vserver_admin_lif(self, vserver_name, vserver_client,
                                  network_info, ipspace_name,
                                  lif_home_ports=None):
        """Create Vserver admin LIF, if defined."""
        network_allocations = network_info.get('admin_network_allocations')
        if not network_allocations:
            return
        LOG.info('Admin network defined for Vserver %s.', vserver_name)

        home_port = None
        if lif_home_ports:
            node_name, home_port = list(lif_home_ports.items())[0]
        else:
            nodes = self._client.list_cluster_nodes()
            node_name = nodes[0]

        network_allocation = network_allocations[0]
        lif_name = self._get_lif_name(node_name, network_allocation)

        self._create_lif(vserver_client, vserver_name, ipspace_name,
                         node_name, lif_name, network_allocation,
                         lif_home_port=home_port)

    @na_utils.trace
    def _create_vserver_routes(self, vserver_client, network_info):
        """Create Vserver route and set gateways."""
        route_gateways = []
        # NOTE(gouthamr): Use the gateway from the tenant subnet/s
        # for the static routes. Do not configure a route for the admin
        # subnet because fast path routing will work for incoming
        # connections and there are no requirements for outgoing
        # connections on the admin network yet.
        for net_allocation in (network_info['network_allocations']):
            if net_allocation['gateway'] not in route_gateways:
                vserver_client.create_route(net_allocation['gateway'])
                route_gateways.append(net_allocation['gateway'])

    @na_utils.trace
    def _get_node_data_port(self, node, client=None):
        desired_client = client or self._client
        port_names = desired_client.list_node_data_ports(node)
        pattern = self.configuration.netapp_port_name_search_pattern
        matched_port_names = [port_name for port_name in port_names
                              if re.match(pattern, port_name)]
        if not matched_port_names:
            raise exception.NetAppException(
                _('Could not find eligible network ports on node %s on which '
                  'to create Vserver LIFs.') % node)
        return matched_port_names[0]

    def _get_lif_name(self, node_name, network_allocation):
        """Get LIF name based on template from manila.conf file."""
        lif_name_args = {
            'node': node_name,
            'net_allocation_id': network_allocation['id'],
        }
        return self.configuration.netapp_lif_name_template % lif_name_args

    @na_utils.trace
    def _create_lif(self, vserver_client, vserver_name, ipspace_name,
                    node_name, lif_name, network_allocation,
                    lif_home_port=None):
        """Creates LIF for Vserver."""
        port = lif_home_port or self._get_node_data_port(node_name)
        vlan = network_allocation['segmentation_id']
        ip_address = network_allocation['ip_address']
        netmask = utils.cidr_to_netmask(network_allocation['cidr'])

        # We can skip the operation if an lif already exists with the same
        # configuration
        if vserver_client.network_interface_exists(
                vserver_name, node_name, port, ip_address, netmask, vlan,
                home_port=lif_home_port):
            msg = ('LIF %(ip)s netmask %(mask)s already exists for '
                   'node %(node)s port %(port)s in vserver %(vserver)s.' % {
                       'ip': ip_address,
                       'mask': netmask,
                       'node': node_name,
                       'vserver': vserver_name,
                       'port': '%(port)s-%(vlan)s' % {'port': port,
                                                      'vlan': vlan}})
            LOG.debug(msg)
            return

        if not lif_home_port:
            mtu = network_allocation.get('mtu') or DEFAULT_MTU
            lif_home_port = (
                self._client.create_port_and_broadcast_domain(
                    node_name, port, vlan, mtu, ipspace_name))

        self._client.create_network_interface(
            ip_address, netmask, node_name, lif_home_port,
            vserver_name, lif_name)

    @na_utils.trace
    def _create_port_and_broadcast_domain(self, ipspace_name, network_info,
                                          client=None):
        desired_client = client or self._client

        # segmentation_id and mtu match across allocations (same network
        # segment); a share-server replica destination has no allocations.
        allocations = network_info.get('network_allocations') or []
        if allocations:
            vlan = allocations[0]['segmentation_id']
            mtu = allocations[0].get('mtu') or DEFAULT_MTU
        else:
            vlan = network_info.get('segmentation_id')
            mtu = network_info.get('mtu') or DEFAULT_MTU

        for node_name in desired_client.list_cluster_nodes():
            port = self._get_node_data_port(node_name, client=desired_client)
            desired_client.create_port_and_broadcast_domain(
                node_name, port, vlan, mtu, ipspace_name)

    @na_utils.trace
    def get_network_allocations_number(self):
        """Get number of network interfaces to be created."""
        return len(self._client.list_cluster_nodes())

    @na_utils.trace
    def get_admin_network_allocations_number(self, admin_network_api):
        """Get number of network allocations for creating admin LIFs."""
        return 1 if admin_network_api else 0

    @na_utils.trace
    def update_server(self, server_details, network_info):
        """Update share server."""
        vserver = server_details.get(
            'vserver_name') if server_details else None

        if not vserver:
            LOG.warning("Vserver not specified for share server being "
                        "updated.")
            return

        elif not self._client.vserver_exists(vserver):
            LOG.warning("Could not find Vserver for share server being "
                        "updated: %s.", vserver)
            return

        # TODO(carthaca): think of comparing existing nfs_config with config of
        # default share type (or better: mainly used share type)
        # and set this (instead of just setting the backend details)
        missing_nfs_config = server_details.get('nfs_config') is None
        if missing_nfs_config:
            nfs_config = self._default_nfs_config
            if self.is_nfs_config_supported:
                share_type = share_types.get_default_share_type()
                extra_specs = share_type.get('extra_specs')
                self._check_nfs_config_extra_specs_validity(extra_specs)
                nfs_config = self._get_nfs_config_provisioning_options(
                    extra_specs)
            server_details['nfs_config'] = jsonutils.dumps(nfs_config)

        self._update_vserver(vserver, network_info)

        if missing_nfs_config:
            return server_details
        else:
            return None

    @na_utils.trace
    def _update_vserver(self, vserver, network_info):
        """Update a Vserver as needed."""
        self._disable_vserver_web_services(vserver)
        self._client.modify_vserver(
            vserver_name=vserver,
            aggregate_names=self._find_matching_aggregates(),
            retention_hours=self.configuration.netapp_delete_retention_hours,
        )
        vserver_client = self._get_api_client(vserver=vserver)
        vserver_client.enable_nfs(
            self.configuration.netapp_enabled_share_protocols,
            method='update')

        for network in network_info:
            self._create_vserver_routes(vserver_client, network)

        security_services = network_info[0].get('security_services')
        if security_services:
            for security_service in security_services:
                if security_service['type'].lower() == 'active_directory':
                    try:
                        vserver_client.configure_certificates()
                    except exception.NetAppException as e:
                        LOG.warning(e.message)

    @na_utils.trace
    def teardown_server(self, server_details, security_services=None):
        """Teardown share server."""
        vserver = server_details.get(
            'vserver_name') if server_details else None

        if not vserver:
            LOG.warning("Vserver not specified for share server being "
                        "deleted. Deletion of share server record will "
                        "proceed anyway.")
            return

        elif not self._client.vserver_exists(vserver):
            LOG.warning("Could not find Vserver for share server being "
                        "deleted: %s. Deletion of share server "
                        "record will proceed anyway.", vserver)
            return

        self._delete_vserver(vserver, security_services=security_services)

    @na_utils.trace
    def _delete_vserver(self, vserver, security_services=None,
                        needs_lock=True):
        """Delete a Vserver plus IPspace and security services as needed."""

        ipspace_name = None

        ipspaces = self._client.get_ipspaces(vserver_name=vserver)
        if ipspaces:
            ipspace = ipspaces[0]
            ipspace_name = ipspace['ipspace']

        vserver_client = self._get_api_client(vserver=vserver)
        network_interfaces = vserver_client.get_network_interfaces()
        snapmirror_policies = self._client.get_snapmirror_policies(vserver)

        interfaces_on_vlans = []
        vlans = []
        for interface in network_interfaces:
            if '-' in interface['home-port']:
                interfaces_on_vlans.append(interface)
                vlans.append(interface['home-port'])

        if vlans:
            vlans = '-'.join(sorted(set(vlans))) if vlans else None
            vlan_id = vlans.split('-')[-1]
        else:
            vlan_id = None

        def _delete_vserver_without_lock():
            # we already deleted the neutron network allocations,
            # make sure those are no longer used
            for interface in network_interfaces:
                if interface['administrative-status'] != 'down':
                    self._client.disable_network_interface(
                        vserver, interface['interface-name'])

            # NOTE(dviroel): always delete all policies before deleting the
            # vserver
            for policy in snapmirror_policies:
                vserver_client.delete_snapmirror_policy(policy)

            # NOTE(dviroel): Attempt to delete all vserver peering
            # created by replication
            self._delete_vserver_peers(vserver)

            self._client.delete_vserver(vserver,
                                        vserver_client,
                                        security_services=security_services)

            if ipspace_name is None:
                return

            ipspace_deleted = self._client.delete_ipspace(ipspace_name)

            ports = set()
            if ipspace_deleted:
                # we don't want to leave any ports behind, clean them all up
                ports.update(ipspace['ports'])
            # NOTE(dviroel): only delete vlans if they are not being used
            # by any ipspaces and data vservers.
            else:
                broadcast_domains = ipspace['broadcast-domains']
                # NOTE(carthaca): filter for degraded ports, those where
                # reachability is down (e.g. because neutron port is gone)
                ports.update(self._client.get_degraded_ports(broadcast_domains,
                                                             ipspace_name))
                # make sure to delete ports of the vserver we are currently
                # deleting (may not be marked degraded, yet)
                for interface in interfaces_on_vlans:
                    port = f"{interface['home-node']}:{interface['home-port']}"
                    ports.add(port)

            self._delete_port_vlans(self._client, ports)

        @utils.synchronized('netapp-VLAN-%s' % vlan_id, external=True)
        def _delete_vserver_with_lock():
            _delete_vserver_without_lock()

        if needs_lock:
            return _delete_vserver_with_lock()
        else:
            return _delete_vserver_without_lock()

    def _delete_port_vlans(_self, client, ports):
        """Delete Port's VLAN configuration

        must be called with a cluster client
        """
        for port_name in ports:
            try:
                node, port = port_name.split(':')
                port, vlan = port.split('-')
                client.delete_vlan(node, port, vlan)
            except exception.NetAppException:
                LOG.exception("Deleting Vserver VLAN failed.")

    @na_utils.trace
    def _delete_vserver_peers(self, vserver):
        vserver_peers = self._get_vserver_peers(vserver=vserver)
        for peer in vserver_peers:
            self._delete_vserver_peer(peer.get('vserver'),
                                      peer.get('peer-vserver'))

    def get_configured_ip_versions(self):
        versions = [4]
        options = self._client.get_net_options()
        if options['ipv6-enabled']:
            versions.append(6)
        return versions

    @na_utils.trace
    def create_share_server_replica(self, context, new_share_server_replica,
                                    share_server_replica_list,
                                    network_info=None):
        """Creates a replica of a share server on the peer backend.

        :param context: request context.
        :param new_share_server_replica: the replica to create; metadata may
            include ``replication_type`` and ``replication_policy``.
        :param share_server_replica_list: existing replicas; the active one
            provides the source share server.

        :return: dict with relationship uuid, replica status and
            backend_details.
        """
        properties = new_share_server_replica.get('metadata') or {}
        replication_policy = (
            self._validate_share_server_replication_type_and_policy(
                properties))
        replication_type = properties.get('replication_type',
                                          na_utils.SYNC_POLICY_TYPE_NAME)

        source_replica = self.find_active_replica(share_server_replica_list)
        source_share_server = source_replica['share_server']
        replica_share_server = new_share_server_replica['share_server']

        destination_ipspace = None
        if network_info:
            # only changes network_info if one of networks has metadata set.
            self._set_network_with_metadata(network_info)
            vlan = network_info[0]['segmentation_id']

            @utils.synchronized('netapp-VLAN-%s' % vlan, external=True)
            def setup_replica_network_with_lock():
                return self._setup_share_server_replica_dest_network(
                    network_info, replica_share_server)

            destination_ipspace = setup_replica_network_with_lock()

        dm_session = data_motion.DataMotionSession()
        return dm_session.create_share_server_replica(
            source_share_server, replica_share_server, replication_type,
            replication_policy, destination_ipspace=destination_ipspace)

    @na_utils.trace
    def _setup_share_server_replica_dest_network(self, network_info,
                                                 replica_share_server):
        """Provision IPspace, VLAN ports and broadcast domain for a replica."""
        self._validate_network_type(network_info)
        self._validate_share_network_subnets(network_info)

        dest_backend = share_utils.extract_host(
            replica_share_server['host'], level='backend_name')
        dest_client = data_motion.get_client_for_backend(
            dest_backend, force_rest_client=True)

        node_name = dest_client.list_cluster_nodes()[0]
        port = self._get_node_data_port(node_name, client=dest_client)
        vlan = network_info[0]['segmentation_id']
        ipspace_name = dest_client.get_ipspace_name_for_vlan_port(
            node_name, port, vlan)

        if (
            ipspace_name is None
            or ipspace_name in client_cmode.CLUSTER_IPSPACES
        ):
            ipspace_name = self._get_or_create_ipspace(network_info[0],
                                                       client=dest_client)

        # A non-segmented replica network resolves to the cluster default
        # IPspace, which needs no port or broadcast domain provisioning.
        if not ipspace_name or ipspace_name in client_cmode.CLUSTER_IPSPACES:
            return None

        self._create_port_and_broadcast_domain(
            ipspace_name, network_info[0], client=dest_client)
        return ipspace_name

    @na_utils.trace
    def update_share_server_replica_state(self, context,
                                          share_server_replica,
                                          share_server_replica_list):
        """Refreshes the SnapMirror relationship; returns the replica_state.

        :param context: request context.
        :param share_server_replica: destination share-server replica.
        :param share_server_replica_list: all replicas; the active entry
            identifies the source share server.

        :return: the Manila replica_state ('in_sync' or 'out_of_sync').
        """
        active = self.find_active_replica(share_server_replica_list)
        dm_session = data_motion.DataMotionSession()
        source_share_server = active['share_server']
        replica_share_server = share_server_replica['share_server']

        src_backend_details = source_share_server.get('backend_details') or {}
        src_vserver = src_backend_details.get('vserver_name')
        dest_backend = share_utils.extract_host(
            replica_share_server['host'], level='backend_name')
        dest_config = data_motion.get_backend_configuration(dest_backend)
        dest_client = data_motion.get_client_for_backend(
            dest_backend, force_rest_client=True)
        backend_details = replica_share_server.get('backend_details') or {}
        dp_dest_svm_name = (backend_details.get('vserver_name')
                            or dest_config.netapp_vserver_name_template
                            % replica_share_server['id'])
        src_path = src_vserver + ':'
        dest_path = dp_dest_svm_name + ':'

        rels = dest_client.get_snapmirror_relationships(
            src_path, dest_path,
            fields='uuid,state,healthy,unhealthy_reason')
        if not rels:
            msg = _("SnapMirror relationship not found for share-server "
                    "replica %s. Delete and recreate the replica.")
            raise exception.NetAppException(
                msg % replica_share_server['id'])
        relationship = rels[0]
        relationship_uuid = relationship['uuid']

        state = relationship.get('state')
        synced_states = (na_utils.SM_IN_SYNC_STATE,
                         na_utils.SM_SNAPMIRRORED_STATE)
        if state in synced_states and relationship.get('healthy'):
            return dm_session.map_snapmirror_state_to_replica_status(
                relationship)

        # ONTAP rejects resync mid-transfer; let the next tick observe it.
        in_progress_states = (na_utils.SM_SYNCHRONIZING_STATE,
                              na_utils.SM_EXPANDING_STATE,
                              na_utils.SM_SHRINKING_STATE)
        if state in in_progress_states:
            return constants.REPLICA_STATE_OUT_OF_SYNC

        # Stalled (out_of_sync / broken_off / paused / uninitialized) or
        # synced-but-unhealthy: fire a non-blocking resync; the periodic
        # task converges later.
        unhealthy_reason = relationship.get('unhealthy_reason')
        if unhealthy_reason:
            reasons = '; '.join(
                r.get('message', '') for r in unhealthy_reason)
            LOG.warning("SnapMirror relationship %(uuid)s is "
                        "%(state)s: %(reason)s.",
                        {'uuid': relationship_uuid, 'state': state,
                         'reason': reasons})
        try:
            dest_client.update_snapmirror_state(
                relationship_uuid, state=na_utils.SM_IN_SYNC_STATE)
        except netapp_api.NaApiError as e:
            msg = _("snapmirror resync failed for relationship "
                    "'%(uuid)s': %(err)s. Delete and recreate the replica.")
            raise exception.NetAppException(
                msg % {'uuid': relationship_uuid, 'err': e})
        return constants.REPLICA_STATE_OUT_OF_SYNC

    @na_utils.trace
    def create_replica(self, context, replica_list, new_replica,
                       access_rules, share_snapshots, share_server=None):
        """Creates the new replica on this backend and sets up SnapMirror.

        It creates the peering between the associated vservers before creating
        the share replica and setting up the SnapMirror.
        """
        # 1. Retrieve source and destination vservers from both replicas,
        # active and and new_replica
        src_vserver, dst_vserver = self._get_vservers_from_replicas(
            context, replica_list, new_replica)

        # 2. Retrieve the active replica host's client and cluster name
        src_replica = self.find_active_replica(replica_list)

        src_replica_host = share_utils.extract_host(
            src_replica['host'], level='backend_name')
        src_replica_client = data_motion.get_client_for_backend(
            src_replica_host, vserver_name=src_vserver)
        # Cluster name is needed for setting up the vserver peering
        src_replica_cluster_name = src_replica_client.get_cluster_name()

        # 3. Retrieve new replica host's client
        new_replica_host = share_utils.extract_host(
            new_replica['host'], level='backend_name')
        new_replica_client = data_motion.get_client_for_backend(
            new_replica_host, vserver_name=dst_vserver)
        new_replica_cluster_name = new_replica_client.get_cluster_name()

        if (dst_vserver != src_vserver
                and not self._get_vserver_peers(dst_vserver, src_vserver)):
            # 3.1. Request vserver peer creation from new_replica's host
            # to active replica's host
            new_replica_client.create_vserver_peer(
                dst_vserver, src_vserver,
                peer_cluster_name=src_replica_cluster_name)

            # 3.2. Accepts the vserver peering using active replica host's
            # client (inter-cluster only)
            if new_replica_cluster_name != src_replica_cluster_name:
                src_replica_client.accept_vserver_peer(src_vserver,
                                                       dst_vserver)

        return (super(NetAppCmodeMultiSVMFileStorageLibrary, self).
                create_replica(context, replica_list, new_replica,
                               access_rules, share_snapshots))

    def delete_replica(self, context, replica_list, replica, share_snapshots,
                       share_server=None):
        """Removes the replica on this backend and destroys SnapMirror.

        Removes the replica, destroys the SnapMirror and delete the vserver
        peering if needed.
        """
        vserver, peer_vserver = self._get_vservers_from_replicas(
            context, replica_list, replica)
        super(NetAppCmodeMultiSVMFileStorageLibrary, self).delete_replica(
            context, replica_list, replica, share_snapshots)

        # Fix for bug 1996907- If snapmirror relationship still exist,
        # deletes those again.
        snapmirrors_des_list = self._get_snapmirrors_destinations(
            vserver, peer_vserver)
        snapmirrors_des_list_from_peer = self._get_snapmirrors_destinations(
            peer_vserver, vserver)
        if snapmirrors_des_list or snapmirrors_des_list_from_peer:
            super(NetAppCmodeMultiSVMFileStorageLibrary, self).delete_replica(
                context, replica_list, replica, share_snapshots)

        # Check if there are no remaining SnapMirror connections and if a
        # vserver peering exists and delete it.
        snapmirrors_from_local = self._get_snapmirrors(vserver, peer_vserver)
        snapmirrors_from_peer = self._get_snapmirrors(peer_vserver, vserver)
        peers = self._get_vserver_peers(peer_vserver, vserver)
        if (not (snapmirrors_from_local or snapmirrors_from_peer
                 or snapmirrors_des_list or snapmirrors_des_list_from_peer)
                and peers):
            self._delete_vserver_peer(peer_vserver, vserver)

    def manage_server(self, context, share_server, identifier, driver_options):
        """Manages a vserver by renaming it and returning backend_details."""
        new_vserver_name = self._get_vserver_name(share_server['id'])
        old_vserver_name = self._get_correct_vserver_old_name(identifier)
        if new_vserver_name != old_vserver_name:
            self._client.rename_vserver(old_vserver_name, new_vserver_name)

        backend_details = {
            'vserver_name': new_vserver_name,
        }

        if self.is_nfs_config_supported:
            nfs_config = self._client.get_nfs_config(
                list(self.NFS_CONFIG_EXTRA_SPECS_MAP.values()),
                new_vserver_name)
            backend_details['nfs_config'] = jsonutils.dumps(nfs_config)

        return new_vserver_name, backend_details

    def unmanage_server(self, server_details, security_services=None):
        pass

    def get_share_server_network_info(
            self, context, share_server, identifier, driver_options):
        """Returns a list of IPs for each vserver network interface."""
        vserver_name = self._get_correct_vserver_old_name(identifier)

        vserver, vserver_client = self._get_vserver(vserver_name=vserver_name)

        interfaces = vserver_client.get_network_interfaces()
        allocations = []
        for lif in interfaces:
            allocations.append(lif['address'])
        return allocations

    def _get_correct_vserver_old_name(self, identifier):

        # In case vserver_name includes the template, we check and add it here
        if not self._client.vserver_exists(identifier):
            return self._get_vserver_name(identifier)
        return identifier

    def _get_snapmirrors(self, vserver, peer_vserver):
        return self._client.get_snapmirrors(
            source_vserver=vserver, dest_vserver=peer_vserver)

    def _get_snapmirrors_destinations(self, vserver, peer_vserver):
        return self._client.get_snapmirror_destinations(
            source_vserver=vserver, dest_vserver=peer_vserver)

    def _get_vservers_from_replicas(self, context, replica_list, new_replica):
        active_replica = self.find_active_replica(replica_list)

        dm_session = data_motion.DataMotionSession()
        vserver = dm_session.get_vserver_from_share(active_replica)
        peer_vserver = dm_session.get_vserver_from_share(new_replica)

        return vserver, peer_vserver

    def _get_vserver_peers(self, vserver=None, peer_vserver=None):
        return self._client.get_vserver_peers(vserver, peer_vserver)

    def _create_vserver_peer(self, context, vserver, peer_vserver):
        self._client.create_vserver_peer(vserver, peer_vserver)

    def _delete_vserver_peer(self, vserver, peer_vserver):
        self._client.delete_vserver_peer(vserver, peer_vserver)

    @na_utils.trace
    def create_share(self, context, share, share_server):
        """Enforce SMas protection on reused share servers."""
        has_replica = self._share_server_has_replica(share_server)
        if has_replica:
            self._wait_for_smas_in_sync_or_reject(share['id'], share_server)
        export = super(NetAppCmodeMultiSVMFileStorageLibrary,
                       self).create_share(context, share, share_server)
        if has_replica:
            self._verify_smas_protected(share, share_server)
        return export

    @staticmethod
    def _share_server_has_replica(share_server):
        """Returns True when the share server has more than one replica."""
        if not share_server:
            return False
        return len(share_server.get('share_server_replica_list') or []) > 1

    @na_utils.trace
    def _get_smas_relationship_from_share_server(self, share_server,
                                                 fields=None):
        """Resolves the SMas SnapMirror relationship via path lookup.

        :param share_server: source share server (replicated).
        :param fields: comma-separated list of fields to retrieve; defaults
            to SMAS relationship identity, state, and health fields. Custom
            field requests include the SMAS policy selection fields.

        :return: relationship record from the peer cluster, or ``None``.
        """
        backend_details = share_server.get('backend_details') or {}
        src_svm = backend_details.get('vserver_name')
        if not src_svm:
            return None
        peer_share_server_replica = self._find_peer_share_server_replica(
            share_server)
        if not peer_share_server_replica:
            return None
        peer_server = peer_share_server_replica.get('share_server') or {}
        peer_host = peer_server.get('host')
        if not peer_host:
            return None
        peer_backend = share_utils.extract_host(
            peer_host, level='backend_name')
        peer_config = data_motion.get_backend_configuration(peer_backend)
        peer_client = data_motion.get_client_for_backend(
            peer_backend, force_rest_client=True)
        peer_backend_details = peer_server.get('backend_details') or {}
        dp_dest_svm = (peer_backend_details.get('vserver_name')
                       or peer_config.netapp_vserver_name_template
                       % peer_server.get('id'))
        if not fields:
            fields = ('uuid,state,policy.uuid,policy.name,policy.type,'
                      'healthy,unhealthy_reason')
        else:
            requested_fields = fields.split(',')
            for policy_field in ('policy.name', 'policy.type'):
                if policy_field not in requested_fields:
                    requested_fields.append(policy_field)
            fields = ','.join(requested_fields)
        rels = peer_client.get_snapmirror_relationships(
            src_svm + ':', dp_dest_svm + ':', fields=fields)
        for relationship in rels:
            policy = relationship.get('policy') or {}
            if (policy.get('name') == na_utils.SMAS_POLICY_NAME
                    and policy.get('type') == na_utils.SYNC_POLICY_TYPE_NAME):
                return relationship
        return None

    @staticmethod
    def _find_peer_share_server_replica(share_server):
        """Returns the first non-active entry in share_server.replicas."""
        for replica in share_server.get('share_server_replica_list') or []:
            if replica.get('replica_state') != constants.REPLICA_STATE_ACTIVE:
                return replica
        return None

    def _wait_for_smas_in_sync_or_reject(self, share_id, share_server):
        # ONTAP rejects volume ops while the SVM relationship transitions.
        relationship = self._get_smas_relationship_from_share_server(
            share_server)
        if not relationship:
            msg = _("Cannot perform this operation on share %(share)s: "
                    "SnapMirror relationship not found for the "
                    "share-server replica.")
            raise exception.NetAppException(msg % {'share': share_id})
        state = relationship.get('state')
        if state == na_utils.SM_IN_SYNC_STATE:
            return
        LOG.debug("Share-server replica for share %(share)s is "
                  "'%(state)s'; waiting for in_sync.",
                  {'share': share_id, 'state': state})
        if self._wait_for_smas_relationship_in_sync(share_server):
            return
        peer_replica = self._find_peer_share_server_replica(share_server)
        replica_id = peer_replica.get('id') if peer_replica else None
        msg = _("Cannot perform this operation on share %(share)s "
                "because share-server replica '%(replica)s' was "
                "'%(state)s' and did not reach in_sync within the "
                "configured timeout. Retry once it is back in_sync.")
        raise exception.NetAppException(
            msg % {'share': share_id, 'replica': replica_id,
                   'state': state})

    def _get_smas_rest_client(self, share_server, vserver_name):
        """REST client for a share server's backend, scoped to its vserver.

        The smas_protection volume field (get_volume_details / patch_volume) is
        REST-only, so force a REST client even on netapp_use_legacy_client
        backends. Derive the backend from the share server's host (the config
        stanza), not self._backend_name (the logical share_backend_name, which
        is not a stanza).
        """
        backend = share_utils.extract_host(
            share_server['host'], level='backend_name')
        return data_motion.get_client_for_backend(
            backend, vserver_name=vserver_name, force_rest_client=True)

    def _get_ldap_rest_client(self, vserver_name):
        """Forced-REST client for LDAP setup (see commit message)."""
        return self._get_client(self.configuration, vserver=vserver_name,
                                force_rest_client=True)

    def _verify_smas_protected(self, share, share_server):
        """Read-back ONTAP smas_protection; raise unless protected."""
        backend_details = share_server.get('backend_details') or {}
        src_svm = backend_details.get('vserver_name')
        if not src_svm:
            msg = _("Cannot verify SMas protection: the share server's "
                    "backend details are missing the vserver name.")
            raise exception.VserverNotSpecified(msg)
        share_name = self._get_backend_share_name(share['id'])
        rest_client = self._get_smas_rest_client(share_server, src_svm)
        volume = rest_client.get_volume_details(
            src_svm, share_name,
            fields='smas_protection,uuid')
        if (volume.get('smas_protection')
                != na_utils.SMAS_PROTECTION_PROTECTED):
            msg = _("Share was created on a replicated share server but "
                    "is not being replicated; the share-server replica "
                    "may be out of sync. The share is in error; delete "
                    "it and retry once the share-server replica is back "
                    "in_sync.")
            raise exception.NetAppException(msg)

    @na_utils.trace
    def _protect_smas_volume_after_break(self, share, share_server):
        backend_details = share_server.get('backend_details') or {}
        dest_svm = backend_details.get('vserver_name')
        if not dest_svm:
            msg = _("Cannot protect volume: the share server's "
                    "backend details are missing the destination "
                    "vserver name.")
            raise exception.NetAppException(msg)
        share_name = self._get_backend_share_name(share['id'])
        rest_client = self._get_smas_rest_client(share_server, dest_svm)
        rest_client.patch_volume(
            dest_svm, share_name,
            {'smas_protection': na_utils.SMAS_PROTECTION_PROTECTED})
        self._verify_smas_protected(share, share_server)

    def create_share_from_snapshot(self, context, share, snapshot,
                                   share_server=None, parent_share=None):
        # NOTE(dviroel): If both parent and child shares are in the same host,
        # they belong to the same cluster, and we can skip all the processing
        # below. Group snapshot is always to the same host too, so we can skip.
        is_group_snapshot = share.get('source_share_group_snapshot_member_id')
        if not is_group_snapshot and parent_share['host'] != share['host']:
            # 1. Retrieve source and destination vservers from source and
            # destination shares
            dm_session = data_motion.DataMotionSession()
            src_vserver = dm_session.get_vserver_from_share(parent_share)
            dest_vserver = dm_session.get_vserver_from_share_server(
                share_server)

            # 2. Retrieve the source share host's client and cluster name
            src_share_host = share_utils.extract_host(
                parent_share['host'], level='backend_name')
            src_share_client = data_motion.get_client_for_backend(
                src_share_host, vserver_name=src_vserver)
            # Cluster name is needed for setting up the vserver peering
            src_share_cluster_name = src_share_client.get_cluster_name()

            # 3. Retrieve new share host's client
            dest_share_host = share_utils.extract_host(
                share['host'], level='backend_name')
            dest_share_client = data_motion.get_client_for_backend(
                dest_share_host, vserver_name=dest_vserver)
            dest_share_cluster_name = dest_share_client.get_cluster_name()
            # If source and destination shares are placed in a different
            # clusters, we'll need the both vserver peered.
            if src_share_cluster_name != dest_share_cluster_name:
                if not self._get_vserver_peers(dest_vserver, src_vserver):
                    # 3.1. Request vserver peer creation from new_replica's
                    # host to active replica's host
                    dest_share_client.create_vserver_peer(
                        dest_vserver, src_vserver,
                        peer_cluster_name=src_share_cluster_name)

                    # 3.2. Accepts the vserver peering using active replica
                    # host's client
                    src_share_client.accept_vserver_peer(src_vserver,
                                                         dest_vserver)

        return (super(NetAppCmodeMultiSVMFileStorageLibrary, self)
                .create_share_from_snapshot(
                    context, share, snapshot, share_server=share_server,
                    parent_share=parent_share))

    @na_utils.trace
    def _is_share_server_compatible(self, share_server, expected_nfs_config):
        """Check if the share server has the given nfs config

        The None and the default_nfs_config should be considered
        as the same configuration.
        """
        nfs_config = share_server.get('backend_details', {}).get('nfs_config')
        share_server_nfs = jsonutils.loads(nfs_config) if nfs_config else None

        if share_server_nfs == expected_nfs_config:
            return True
        elif (share_server_nfs is None and
              expected_nfs_config == self._default_nfs_config):
            return True
        elif (expected_nfs_config is None and
              share_server_nfs == self._default_nfs_config):
            return True

        return False

    def choose_share_server_compatible_with_share(self, context, share_servers,
                                                  share, snapshot=None,
                                                  share_group=None,
                                                  encryption_key_ref=None):
        """Method that allows driver to choose share server for provided share.

        If compatible share-server is not found, method should return None.
        :param context: Current context
        :param share_servers: list with share-server models
        :param share:  share model
        :param snapshot: snapshot model
        :param share_group: ShareGroup model with shares
        :param encryption_key_ref: Encryption key reference
        :returns: share-server or None
        """
        if not share_servers:
            # No share server to reuse
            return None

        nfs_config = None
        extra_specs = share_types.get_extra_specs_from_share(share)

        if self.is_nfs_config_supported:
            nfs_config = self._get_nfs_config_provisioning_options(extra_specs)

        provisioning_options = self._get_provisioning_options(extra_specs)

        cache_key = self._get_share_server_compatibility_cache_key(
            share_servers, share, share_group, encryption_key_ref,
            nfs_config, provisioning_options)
        cached_share_server = self._get_cached_share_server_compatibility(
            cache_key, share_servers, share, share_group, encryption_key_ref,
            nfs_config, provisioning_options)
        if cached_share_server is not None:
            return cached_share_server

        # Get FPolicy extra specs to avoid incompatible share servers
        fpolicy_ext_to_include = provisioning_options.get(
            'fpolicy_extensions_to_include')
        fpolicy_ext_to_exclude = provisioning_options.get(
            'fpolicy_extensions_to_exclude')
        fpolicy_file_operations = provisioning_options.get(
            'fpolicy_file_operations')

        # Avoid the reuse of 'dp_protection' vservers:
        for share_server in share_servers:
            if self._check_reuse_share_server(
                    share_server, nfs_config, share=share,
                    share_group=share_group,
                    fpolicy_ext_include=fpolicy_ext_to_include,
                    fpolicy_ext_exclude=fpolicy_ext_to_exclude,
                    fpolicy_file_operations=fpolicy_file_operations,
                    encryption_key_ref=encryption_key_ref):
                self._cache_share_server_compatibility(
                    cache_key, share_server['id'])
                return share_server

        #  There is no compatible share server to be reused
        return None

    def _get_share_server_compatibility_cache_key(self, share_servers, share,
                                                  share_group,
                                                  encryption_key_ref,
                                                  nfs_config,
                                                  provisioning_options):
        share_server_ids = tuple(server['id'] for server in share_servers)
        share_host = share.get('host') if share else None
        share_group_id = share_group.get('id') if share_group else None
        share_group_server_id = (
            share_group.get('share_server_id') if share_group else None)
        if self.is_nfs_config_supported:
            nfs_config = jsonutils.dumps(nfs_config, sort_keys=True)
        else:
            nfs_config = None
        cache_dimensions = (
            self._backend_name,
            share_host,
            share_group_id,
            share_group_server_id,
            encryption_key_ref,
            nfs_config,
            provisioning_options.get('fpolicy_extensions_to_include'),
            provisioning_options.get('fpolicy_extensions_to_exclude'),
            provisioning_options.get('fpolicy_file_operations'),
            share_server_ids,
        )
        return cache_dimensions

    def _get_cached_share_server_compatibility(self, cache_key, share_servers,
                                               share, share_group,
                                               encryption_key_ref, nfs_config,
                                               provisioning_options):
        hot_ttl = (
            self.configuration.
            netapp_share_server_compatibility_cache_hot_ttl)
        warm_ttl = (
            self.configuration.
            netapp_share_server_compatibility_cache_warm_ttl)
        # NOTE: the lock only guards the cache dict itself. The compatibility
        # re-check below issues ONTAP calls and must not run while holding it.
        with self._share_server_compatibility_cache_lock:
            cached_entry = self._share_server_compatibility_cache.get(
                cache_key)
            cache_age = (time.time() - cached_entry['timestamp']
                         if cached_entry else None)
            if cached_entry and cache_age > warm_ttl:
                self._share_server_compatibility_cache.pop(cache_key, None)
                cached_entry = None
        if not cached_entry:
            return None
        cached_share_server = next(
            (share_server for share_server in share_servers
             if share_server['id'] == cached_entry['share_server_id']),
            None)
        if not cached_share_server:
            self._evict_share_server_compatibility(cache_key, cached_entry)
            return None
        if cache_age <= hot_ttl:
            return cached_share_server
        if self._check_reuse_share_server(
                cached_share_server, nfs_config, share=share,
                share_group=share_group,
                fpolicy_ext_include=provisioning_options.get(
                    'fpolicy_extensions_to_include'),
                fpolicy_ext_exclude=provisioning_options.get(
                    'fpolicy_extensions_to_exclude'),
                fpolicy_file_operations=provisioning_options.get(
                    'fpolicy_file_operations'),
                encryption_key_ref=encryption_key_ref):
            return cached_share_server
        self._evict_share_server_compatibility(cache_key, cached_entry)
        return None

    def _evict_share_server_compatibility(self, cache_key, cached_entry):
        """Drop a cache entry, unless another thread already replaced it."""
        with self._share_server_compatibility_cache_lock:
            current = self._share_server_compatibility_cache.get(cache_key)
            if current is cached_entry:
                self._share_server_compatibility_cache.pop(cache_key, None)

    def _cache_share_server_compatibility(self, cache_key, share_server_id):
        with self._share_server_compatibility_cache_lock:
            self._share_server_compatibility_cache[cache_key] = {
                'share_server_id': share_server_id,
                'timestamp': time.time(),
            }

    @na_utils.trace
    def _check_reuse_share_server(self, share_server, nfs_config, share=None,
                                  share_group=None, fpolicy_ext_include=None,
                                  fpolicy_ext_exclude=None,
                                  fpolicy_file_operations=None,
                                  encryption_key_ref=None):
        """Check whether the share_server can be reused or not."""

        LOG.debug('Checking if the encryption key ref passed is already '
                  'configured for the existing share_servers')
        if (encryption_key_ref and encryption_key_ref !=
           share_server['encryption_key_ref']):
            msg = _('The available share server %(server_id)s is already '
                    'configured with a different '
                    'encryption-key-ref') % {
                'server_id': share_server['id']}
            LOG.warning(msg)
            return False

        if (share_group and share_group.get('share_server_id') !=
                share_server['id']):
            return False

        backend_name = share_utils.extract_host(share_server['host'],
                                                level='backend_name')
        try:
            vserver_name, client = self._get_vserver(share_server,
                                                     backend_name=backend_name)
        except (exception.InvalidInput,
                exception.VserverNotSpecified,
                exception.VserverNotFound) as error:
            LOG.warning("Could not determine vserver for reuse of "
                        "share server. Share server: %(ss)s - Error: %(err)s",
                        {'ss': share_server, 'err': error})
            return False
        vserver_info = client.get_vserver_info(vserver_name)
        if (vserver_info.get('operational_state') != 'running'
                or vserver_info.get('state') != 'running'
                or vserver_info.get('subtype') != 'default'):
            return False

        if share:
            share_pool = share_utils.extract_host(
                share['host'], level='pool')
            if self._is_flexgroup_pool(share_pool):
                share_pool_list = self._get_flexgroup_aggregate_list(
                    share_pool)
            else:
                share_pool_list = [share_pool]
            aggr_list = client.list_vserver_aggregates()
            if not set(share_pool_list).issubset(set(aggr_list)):
                return False

        if self.is_nfs_config_supported:
            # NOTE(felipe_rodrigues): Do not check that the share nfs_config
            # matches with the group nfs_config, because the API guarantees
            # that the share type is an element of the group types.
            return self._is_share_server_compatible(share_server, nfs_config)

        if fpolicy_ext_include or fpolicy_ext_exclude:
            fpolicies = client.get_fpolicy_policies_status()
            if len(fpolicies) >= self.FPOLICY_MAX_VSERVER_POLICIES:
                # This share server already reached it maximum number of
                # policies, we need to check if we can reuse one, otherwise,
                # it is not suitable for this share.
                reusable_scope = self._find_reusable_fpolicy_scope(
                    share, client,
                    fpolicy_extensions_to_include=fpolicy_ext_include,
                    fpolicy_extensions_to_exclude=fpolicy_ext_exclude,
                    fpolicy_file_operations=fpolicy_file_operations)
                if not reusable_scope:
                    return False

        return True

    @na_utils.trace
    def choose_share_server_compatible_with_share_group(
            self, context, share_servers, share_group_ref,
            share_group_snapshot=None):
        """Choose the server compatible with group.

        If the NFS configuration is supported, it will check that the group
        types agree for the NFS extra-specs values.
        """
        if not share_servers:
            # No share server to reuse
            return None

        nfs_config = None
        if self.is_nfs_config_supported:
            nfs_config = self._get_nfs_config_share_group(share_group_ref)

        # NOTE(dviroel): FPolicy extra-specs won't be conflicting, since
        #  multiple policies can be created. The maximum number of policies or
        #  the reusability of existing ones, can only be analyzed at share
        #  instance creation.
        for share_server in share_servers:
            if self._check_reuse_share_server(share_server, nfs_config):
                return share_server

        return None

    @na_utils.trace
    def _get_nfs_config_share_group(self, share_group_ref):
        """Get the NFS config of the share group.

        In case the group types do not agree for the NFS config, it throws an
        exception.
        """
        nfs_config = None
        first = True
        for st in share_group_ref.get('share_types', []):
            extra_specs = share_types.get_share_type_extra_specs(
                st['share_type_id'])

            if first:
                self._check_nfs_config_extra_specs_validity(extra_specs)
                nfs_config = self._get_nfs_config_provisioning_options(
                    extra_specs)
                first = False
                continue

            type_nfs_config = self._get_nfs_config_provisioning_options(
                extra_specs)
            if nfs_config != type_nfs_config:
                msg = _("The specified share_types cannot have "
                        "conflicting values for the NFS configuration "
                        "extra-specs.")
                raise exception.InvalidInput(reason=msg)

        return nfs_config

    @na_utils.trace
    def delete_share(self, context, share, share_server=None):
        """Deletes a share, removing it from replication first if needed."""
        has_share_server_replica = self._share_server_has_replica(share_server)
        if has_share_server_replica:
            self._unprotect_smas_share(share, share_server)
            self._wait_for_smas_relationship_in_sync_after_unprotect(
                share, share_server)
        super(NetAppCmodeMultiSVMFileStorageLibrary, self).delete_share(
            context, share, share_server=share_server)
        if has_share_server_replica:
            self._safety_net_delete_destination_volume(share, share_server)

    @na_utils.trace
    def _get_peer_share_server_replica_context(self, share_server):
        """Resolves the peer replica's share server, client and dest SVM.

        :param share_server: source share server (replicated).
        :return: tuple ``(peer_server, peer_client, dp_dest_svm)``; any
            element is ``None`` if it can't be resolved (no peer replica,
            no host, or the peer backend is unreachable).
        """
        peer_replica = self._find_peer_share_server_replica(share_server)
        if not peer_replica:
            return None, None, None
        peer_server = peer_replica.get('share_server') or {}
        peer_host = peer_server.get('host')
        if not peer_host:
            return None, None, None
        peer_backend = share_utils.extract_host(
            peer_host, level='backend_name')
        peer_config = data_motion.get_backend_configuration(peer_backend)
        peer_details = peer_server.get('backend_details') or {}
        dp_dest_svm = (peer_details.get('vserver_name')
                       or peer_config.netapp_vserver_name_template
                       % peer_server.get('id'))
        try:
            peer_client = data_motion.get_client_for_backend(
                peer_backend, force_rest_client=True)
        except Exception:
            return peer_server, None, dp_dest_svm
        return peer_server, peer_client, dp_dest_svm

    @na_utils.trace
    def _unprotect_smas_share(self, share, share_server):
        """Removes the share from its SMas relationship and cleans up.

        :param share: share record being deleted.
        :param share_server: source share server hosting the share.
        """
        backend_details = share_server.get('backend_details') or {}
        src_svm = backend_details.get('vserver_name')
        if not src_svm:
            return
        share_volume_name = self._get_backend_share_name(share['id'])
        rest_client = self._get_smas_rest_client(share_server, src_svm)
        try:
            volume = rest_client.get_volume_details(
                src_svm, share_volume_name,
                fields='smas_protection,uuid')
        except exception.NetAppException:
            # Source volume already gone -- nothing to unprotect.
            return
        protection = volume.get('smas_protection')
        if protection != na_utils.SMAS_PROTECTION_PROTECTED:
            LOG.debug("Share %(share)s is not being replicated "
                      "(smas_protection=%(protection)s); skipping.",
                      {'share': share_volume_name, 'protection': protection})
            return

        # Step 1 (only for protected shares): wait for in_sync.
        self._wait_for_smas_in_sync_or_reject(share['id'], share_server)

        # Step 2: Unprotect the share.
        rest_client.patch_volume(
            src_svm, share_volume_name,
            {'smas_protection': na_utils.SMAS_PROTECTION_UNPROTECTED})

        # Post-job verification (single GET, no poll).
        vol_info = rest_client.get_volume_details(
            src_svm, share_volume_name, fields='smas_protection,uuid')
        if (vol_info.get('smas_protection')
                == na_utils.SMAS_PROTECTION_PROTECTED):
            msg = _("Failed to remove the share from share-server "
                    "replication; aborting destination cleanup. "
                    "Retry the delete.")
            raise exception.NetAppException(msg)

        # Step 3 Clear destination junction + delete dest volume.
        dp_dest_server, dp_dest_client, dp_dest_svm = (
            self._get_peer_share_server_replica_context(share_server))
        if not dp_dest_server:
            return
        if not dp_dest_client:
            LOG.warning("Destination cluster unreachable while removing "
                        "share %s from share-server replication; manual "
                        "cleanup of the destination volume may be needed.",
                        share['id'])
            return
        try:
            dp_dest_client.patch_volume(
                dp_dest_svm, share_volume_name, {'nas': {'path': ''}})
        except (exception.NetAppException, netapp_api.NaApiError) as e:
            LOG.warning("Could not clear destination junction for share "
                        "%(id)s on SVM %(svm)s: %(err)s. Continuing.",
                        {'id': share['id'], 'svm': dp_dest_svm, 'err': e})
        try:
            dp_dest_client.delete_volume(share_volume_name)
        except (exception.NetAppException, netapp_api.NaApiError) as e:
            LOG.warning("Could not delete destination volume for share "
                        "%(id)s on SVM %(svm)s: %(err)s. Continuing.",
                        {'id': share['id'], 'svm': dp_dest_svm, 'err': e})

    @na_utils.trace
    def _wait_for_smas_relationship_in_sync(self, share_server, timeout=None):
        """Returns True once the SVM level SMas relationship is in_sync."""
        if not timeout:
            timeout = (self.configuration.
                       netapp_smas_wait_for_insync_timeout)
        interval = na_utils.SMAS_IN_SYNC_POLL_INTERVAL
        retries = int(timeout / interval) or 1

        @utils.retry(exception.ShareBackendException, interval=interval,
                     retries=retries, backoff_rate=1)
        def wait_for_state():
            relationship = self._get_smas_relationship_from_share_server(
                share_server)
            if not relationship:
                return
            state = relationship.get('state')
            if state == na_utils.SM_IN_SYNC_STATE:
                return

            msg = _("SnapMirror relationship %(uuid)s hasn't reached "
                    "in_sync state yet. Current state is "
                    "%(state)s.") % {'uuid': relationship.get('uuid'),
                                     'state': state}
            LOG.debug(msg)
            raise exception.ShareBackendException(msg)

        try:
            wait_for_state()
        except exception.ShareBackendException:
            return False
        return True

    @na_utils.trace
    def _wait_for_smas_relationship_in_sync_after_unprotect(
            self, share, share_server, timeout=None):
        """Waits for the SMas relationship to settle back to in_sync.

        Unprotecting leaves the relationship transiently 'shrinking',
        and ONTAP rejects deleting a volume that is still a SnapMirror
        source, so callers must wait before deleting the share's volume.

        :param share: share record being deleted.
        :param share_server: source share server (replicated).
        :param timeout: how long (in seconds) to wait for the
            relationship to reach the 'in_sync' state.

        :raises NetAppException: if the relationship doesn't reach
            'in_sync' within the timeout and
            ``netapp_smas_require_insync_after_unprotect`` is enabled.
            By default that option is disabled, so this method instead
            logs a warning and returns normally, letting the caller
            proceed with deletion.
        """
        if not self._wait_for_smas_relationship_in_sync(share_server,
                                                        timeout=timeout):
            if self.configuration.netapp_smas_require_insync_after_unprotect:
                msg = _("Cannot delete share %(share)s: SnapMirror "
                        "relationship did not return to in_sync "
                        "state within the configured timeout "
                        "after unprotecting share %(share)s on share "
                        "server %(server)s. Retry the delete once the "
                        "share-server replica is back in_sync.") % {
                            'share': share['id'],
                            'server': share_server.get('id')}
                raise exception.NetAppException(msg)
            LOG.warning("SnapMirror relationship did not return to "
                        "in_sync state within the configured timeout "
                        "after unprotecting share %(share)s on share "
                        "server %(server)s; proceeding with share "
                        "deletion anyway because "
                        "'netapp_smas_require_insync_after_unprotect' "
                        "is disabled.",
                        {'share': share['id'],
                         'server': share_server.get('id')})

    @na_utils.trace
    def _safety_net_delete_destination_volume(self, share, share_server):
        """Best-effort cleanup of a leftover destination volume, if any."""
        peer_server, peer_client, dp_dest_svm = (
            self._get_peer_share_server_replica_context(share_server))
        if not peer_server or not peer_client:
            return
        share_name = self._get_backend_share_name(share['id'])
        try:
            peer_client.get_volume_details(dp_dest_svm, share_name)
        except exception.NetAppException:
            # Destination volume already gone -- nothing to clean up.
            return
        try:
            peer_client.delete_volume(share_name)
        except (exception.NetAppException, netapp_api.NaApiError) as e:
            LOG.warning("Could not delete leftover destination volume for "
                        "share %(id)s on SVM %(svm)s: %(err)s. Manual "
                        "cleanup of the destination volume is required.",
                        {'id': share['id'], 'svm': dp_dest_svm, 'err': e})

    @na_utils.trace
    def manage_existing(self, share, driver_options, share_server=None):

        # In case NFS config is supported, the share's nfs_config must be the
        # same as the server
        if share_server and self.is_nfs_config_supported:
            extra_specs = share_types.get_extra_specs_from_share(share)
            nfs_config = self._get_nfs_config_provisioning_options(extra_specs)
            if not self._is_share_server_compatible(share_server, nfs_config):
                args = {'server_id': share_server['id']}
                msg = _('Invalid NFS configuration for the server '
                        '%(server_id)s . The extra-specs must match the '
                        'values of NFS of the server.')
                raise exception.NetAppException(msg % args)

        return (super(NetAppCmodeMultiSVMFileStorageLibrary, self).
                manage_existing(share, driver_options,
                                share_server=share_server))

    @na_utils.trace
    def _check_compatibility_using_svm_dr(
            self, src_client, dest_client, shares_request_spec, pools):
        """Send a request to pause a migration.

        :param src_client: source cluster client.
        :param dest_client: destination cluster client.
        :param shares_request_spec: shares specifications.
        :param pools: pools to be used during the migration.
        :returns server migration mechanism name and compatibility result
            example: (svm_dr, True).
        """
        method = SERVER_MIGRATE_SVM_DR
        if (not src_client.is_svm_dr_supported()
                or not dest_client.is_svm_dr_supported()):
            msg = _("Cannot perform server migration because at leat one of "
                    "the backends doesn't support SVM DR.")
            LOG.error(msg)
            return method, False

        # Check that server does not have any FlexGroup volume.
        if src_client.is_flexgroup_supported():
            dm_session = data_motion.DataMotionSession()
            for req_spec in shares_request_spec.get('shares_req_spec', []):
                share_instance = req_spec.get('share_instance_properties', {})
                host = share_instance.get('host')
                if self.is_flexgroup_destination_host(host, dm_session):
                    msg = _("Cannot perform server migration since a "
                            "FlexGroup was encountered in share server to be "
                            "migrated.")
                    LOG.error(msg)
                    return method, False

        # Check capacity.
        server_total_size = (shares_request_spec.get('shares_size', 0) +
                             shares_request_spec.get('snapshots_size', 0))
        # NOTE(dviroel): If the backend has a 'max_over_subscription_ratio'
        # configured and greater than 1, we'll consider thin provisioning
        # enable for all shares.
        thin_provisioning = self.configuration.max_over_subscription_ratio > 1
        if self.configuration.netapp_server_migration_check_capacity is True:
            if not self._check_capacity_compatibility(pools, thin_provisioning,
                                                      server_total_size):
                msg = _("Cannot perform server migration because destination "
                        "host doesn't have enough free space.")
                LOG.error(msg)
                return method, False
        return method, True

    @na_utils.trace
    def _get_job_uuid(self, job):
        """Get the uuid of a job."""
        job = job.get("job", {})
        return job.get("uuid")

    @na_utils.trace
    def _wait_for_operation_status(
            self, operation_id, func_get_operation, desired_status='success',
            timeout=None):
        """Waits until a given operation reachs the desired status.

        :param operation_id: ID of the operation to be searched.
        :param func_get_operation: Function to be used to get the operation
            details.
        :param desired_status: Operation expected status.
        :param timeout: How long (in seconds) should the driver wait for the
            status to be reached.

        """
        if not timeout:
            timeout = (
                self.configuration.netapp_server_migration_state_change_timeout
            )
        interval = 10
        retries = int(timeout / interval) or 1

        @utils.retry(exception.ShareBackendException, interval=interval,
                     retries=retries, backoff_rate=1)
        def wait_for_status():
            # Get the job based on its id.
            operation = func_get_operation(operation_id)
            status = operation.get("status") or operation.get("state")

            if status != desired_status:
                msg = _(
                    "Operation %(operation_id)s didn't reach status "
                    "%(desired_status)s. Current status is %(status)s.") % {
                    'operation_id': operation_id,
                    'desired_status': desired_status,
                    'status': status
                }
                LOG.debug(msg)

                # Failed, no need to retry.
                if status == 'error':
                    msg = _('Operation %(operation_id)s is in error status.'
                            'Reason: %(message)s')
                    raise exception.NetAppException(
                        msg % {'operation_id': operation_id,
                               'message': operation.get('message')})

                # Didn't fail, so we can retry.
                raise exception.ShareBackendException(msg)

            elif status == desired_status:
                msg = _(
                    'Operation %(operation_id)s reached status %(status)s.')
                LOG.debug(
                    msg, {'operation_id': operation_id, 'status': status})
                return

        try:
            wait_for_status()
        except exception.NetAppException:
            raise
        except exception.ShareBackendException:
            msg_args = {'operation_id': operation_id, 'status': desired_status}
            msg = _('Timed out while waiting for operation %(operation_id)s '
                    'to reach status %(status)s') % msg_args
            raise exception.NetAppException(msg)

    @na_utils.trace
    def _check_compatibility_for_svm_migrate(
            self, source_cluster_name, source_share_server_name,
            source_share_server, dest_aggregates, dest_client):
        """Checks if the migration can be performed using SVM Migrate.

        1. Send the request to the backed to check if the migration is possible
        2. Wait until the job finishes checking the migration status
        """

        # Reuse network information from the source share server in the SVM
        # Migrate if the there was no share network changes.
        network_info = {
            'network_allocations':
                source_share_server['network_allocations'],
            'neutron_subnet_id':
                source_share_server['share_network_subnets'][0].get(
                    'neutron_subnet_id'),
            'neutron_net_id':
                source_share_server['share_network_subnets'][0].get(
                    'neutron_net_id'),
        }

        # Check the LIF creation on destination cluster when
        # 'netapp_restrict_lif_creation_per_ha_pair' option is set
        # to true.
        if self.configuration.netapp_restrict_lif_creation_per_ha_pair:
            self._check_data_lif_count_limit_reached_for_ha_pair(dest_client)

        vlan = network_info['network_allocations'][0]['segmentation_id']

        # 2. Create new ipspace, port and broadcast domain.
        destination_ipspace = self._get_or_create_ipspace(network_info,
                                                          client=dest_client)
        self._create_port_and_broadcast_domain(
            destination_ipspace, network_info)

        def _cleanup_ipspace(ipspace):
            if not dest_client.delete_ipspace(ipspace):
                LOG.info(
                    'Did not delete ipspace used to check the compatibility '
                    'for SVM Migrate. It is possible that it was reused and '
                    'there are other entities consuming it.')

            if vlan:
                port = None
                for node in dest_client.list_cluster_nodes():
                    port = port or self._get_node_data_port(node)
                    dest_client.delete_vlan(node, port, vlan)

        # 1. Sends the request to the backend.
        try:
            job = dest_client.svm_migration_start(
                source_cluster_name, source_share_server_name, dest_aggregates,
                dest_ipspace=destination_ipspace, check_only=True)
        except Exception:
            LOG.error('Failed to check compatibility for migration.')
            _cleanup_ipspace(destination_ipspace)
            raise

        job_id = self._get_job_uuid(job)

        try:
            # 2. Wait until the job to check the migration status concludes.
            self._wait_for_operation_status(
                job_id, dest_client.get_migration_check_job_state)
            _cleanup_ipspace(destination_ipspace)
            return True
        except exception.NetAppException:
            # Performed the check with the given parameters and the backend
            # returned an error, so the migration is not compatible
            _cleanup_ipspace(destination_ipspace)
            return False

    @na_utils.trace
    def _check_for_migration_support(
            self, src_client, dest_client, source_share_server,
            shares_request_spec, src_cluster_name, pools):
        """Checks if the migration is supported and chooses the way to do it

        In terms of performance, SVM Migrate is more adequate and it should
        be prioritised over a SVM DR migration. If both source and destination
        clusters do not support SVM Migrate, then SVM DR is the option to be
        used.
        1. Checks if both source and destination clients support SVM Migrate.
        2. Requests the migration.
        """

        # 1. Checks if both source and destination clients support SVM Migrate.
        if (dest_client.is_svm_migrate_supported()
                and src_client.is_svm_migrate_supported()):
            source_share_server_name = (
                source_share_server["backend_details"]["vserver_name"])

            # Check if the migration is supported.
            try:
                result = self._check_compatibility_for_svm_migrate(
                    src_cluster_name, source_share_server_name,
                    source_share_server, self._find_matching_aggregates(),
                    dest_client)
                return SERVER_MIGRATE_SVM_MIGRATE, result
            except Exception:
                LOG.error('Failed to check the compatibility for the share '
                          'server migration using SVM Migrate.')
                return SERVER_MIGRATE_SVM_MIGRATE, False

        # SVM Migrate is not supported, try to check the compatibility using
        # SVM DR.
        return self._check_compatibility_using_svm_dr(
            src_client, dest_client, shares_request_spec, pools)

    @na_utils.trace
    def share_server_migration_check_compatibility(
            self, context, source_share_server, dest_host, old_share_network,
            new_share_network, shares_request_spec):

        not_compatible = {
            'compatible': False,
            'writable': None,
            'nondisruptive': None,
            'preserve_snapshots': None,
            'migration_cancel': None,
            'migration_get_progress': None,
            'share_network_id': None,
        }

        # We need cluster creds, of course
        if not self._have_cluster_creds:
            msg = _("Cluster credentials have not been configured with this "
                    "share driver. Cannot perform server migration operation.")
            LOG.error(msg)
            return not_compatible

        src_backend_name = share_utils.extract_host(
            source_share_server['host'], level='backend_name')
        src_vserver, src_client = self._get_vserver(
            source_share_server, backend_name=src_backend_name)
        dest_backend_name = share_utils.extract_host(dest_host,
                                                     level='backend_name')
        # Block migration within the same backend.
        if src_backend_name == dest_backend_name:
            msg = _("Cannot perform server migration within the same backend. "
                    "Please choose a destination host different from the "
                    "source.")
            LOG.error(msg)
            return not_compatible

        src_cluster_name = src_client.get_cluster_name()
        # NOTE(dviroel): This call is supposed to made in the destination host
        dest_cluster_name = self._client.get_cluster_name()
        # Must be in different clusters too, SVM-DR restriction
        if src_cluster_name == dest_cluster_name:
            msg = _("Cannot perform server migration within the same cluster. "
                    "Please choose a destination host that's in a different "
                    "cluster.")
            LOG.error(msg)
            return not_compatible

        # Blocking multiple subnets
        new_subnets = new_share_network.get('share_network_subnets', [])
        old_subnets = old_share_network.get('share_network_subnets', [])
        if (len(new_subnets) != 1) or (len(old_subnets) != 1):
            msg = _("Cannot perform server migration for share network"
                    "with multiple subnets.")
            LOG.error(msg)
            return not_compatible

        pools = self._get_pools()

        # NOTE(dviroel): These clients can only be used for non-tunneling
        # requests.
        dst_client = data_motion.get_client_for_backend(dest_backend_name,
                                                        vserver_name=None)

        migration_method, compatibility = self._check_for_migration_support(
            src_client, dst_client, source_share_server, shares_request_spec,
            src_cluster_name, pools)

        if not compatibility:
            return not_compatible

        # Blocking different security services for now
        if old_share_network['id'] != new_share_network['id']:
            new_sec_services = new_share_network.get('security_services', [])
            old_sec_services = old_share_network.get('security_services', [])
            if new_sec_services or old_sec_services:
                new_sec_serv_ids = [ss['id'] for ss in new_sec_services]
                old_sec_serv_ids = [ss['id'] for ss in old_sec_services]
                if not set(new_sec_serv_ids) == set(old_sec_serv_ids):
                    msg = _("Cannot perform server migration for different "
                            "security services. Please choose a suitable "
                            "share network that matches the source security "
                            "service.")
                    LOG.error(msg)
                    return not_compatible

        # Check 'netapp_flexvol_encryption' and 'revert_to_snapshot_support'
        specs_to_validate = ('netapp_flexvol_encryption',
                             'revert_to_snapshot_support')
        for req_spec in shares_request_spec.get('shares_req_spec', []):
            extra_specs = req_spec.get('share_type', {}).get('extra_specs', {})
            for spec in specs_to_validate:
                if extra_specs.get(spec) and not pools[0][spec]:
                    msg = _("Cannot perform server migration since the "
                            "destination host doesn't support the required "
                            "extra-spec %s.") % spec
                    LOG.error(msg)
                    return not_compatible
            # TODO(dviroel): disk_type extra-spec

        nondisruptive = (migration_method == SERVER_MIGRATE_SVM_MIGRATE)

        compatibility = {
            'compatible': True,
            'writable': True,
            'nondisruptive': nondisruptive,
            'preserve_snapshots': True,
            'share_network_id': new_share_network['id'],
            'migration_cancel': True,
            'migration_get_progress': False,
        }

        return compatibility

    @na_utils.trace
    def _migration_start_using_svm_dr(
            self, source_share_server, dest_share_server):
        """Start share server migration using SVM DR.

        1. Create vserver peering between source and destination
        2. Create SnapMirror
        """
        src_backend_name = share_utils.extract_host(
            source_share_server['host'], level='backend_name')
        src_vserver, src_client = self._get_vserver(
            share_server=source_share_server, backend_name=src_backend_name)
        src_cluster = src_client.get_cluster_name()

        dest_backend_name = share_utils.extract_host(
            dest_share_server['host'], level='backend_name')
        dest_vserver, dest_client = self._get_vserver(
            share_server=dest_share_server, backend_name=dest_backend_name)
        dest_cluster = dest_client.get_cluster_name()

        # 1. Check and create vserver peer if needed
        if not self._get_vserver_peers(dest_vserver, src_vserver):
            # Request vserver peer creation from destination to source
            # NOTE(dviroel): vserver peering rollback is handled by
            # '_delete_vserver' function.
            dest_client.create_vserver_peer(
                dest_vserver, src_vserver,
                peer_cluster_name=src_cluster)

            # Accepts the vserver peering using active replica host's
            # client (inter-cluster only)
            if dest_cluster != src_cluster:
                src_client.accept_vserver_peer(src_vserver, dest_vserver)

        # 2. Create SnapMirror
        dm_session = data_motion.DataMotionSession()
        try:
            dm_session.create_snapmirror_svm(source_share_server,
                                             dest_share_server)
        except Exception:
            # NOTE(dviroel): vserver peer delete will be handled on vserver
            # teardown
            dm_session.cancel_snapmirror_svm(source_share_server,
                                             dest_share_server)
            msg_args = {
                'src': source_share_server['id'],
                'dest': dest_share_server['id'],
            }
            msg = _('Could not initialize SnapMirror between %(src)s and '
                    '%(dest)s vservers.') % msg_args
            raise exception.NetAppException(message=msg)
        return None

    @na_utils.trace
    def _migration_start_using_svm_migrate(
            self, context, source_share_server, dest_share_server, src_client,
            dest_client):
        """Start share server migration using SVM Migrate.

        1. Check if share network reusage is supported
        2. Create a new ipspace, port and broadcast domain to the dest server
        3. Send the request start the share server migration
        4. Read the job id and get the id of the migration
        5. Set the migration uuid in the backend details
        """

        # 1. Check if share network reusage is supported
        # NOTE(carloss): if share network was not changed, SVM migrate can
        # reuse the network allocation from the source share server, so as
        # Manila haven't made new allocations, we can just get allocation data
        # from the source share server.
        if not dest_share_server['network_allocations']:
            share_server_network_info = source_share_server
        else:
            share_server_network_info = dest_share_server

        # Reuse network information from the source share server in the SVM
        # Migrate if the there was no share network changes.
        network_info = {
            'network_allocations':
                share_server_network_info['network_allocations'],
            'neutron_subnet_id':
                share_server_network_info['share_network_subnets'][0].get(
                    'neutron_subnet_id'),
            'neutron_net_id':
                share_server_network_info['share_network_subnets'][0].get(
                    'neutron_net_id'),
        }

        # 2. Create new ipspace, port and broadcast domain.
        # NOTE(carthaca): since we execute this always on the share service of
        # the dest host: dest_client equals self._client
        destination_ipspace = self._get_or_create_ipspace(network_info,
                                                          client=dest_client)
        self._create_port_and_broadcast_domain(
            destination_ipspace, network_info)

        # Prepare the migration request.
        src_cluster_name = src_client.get_cluster_name()
        source_share_server_name = (
            source_share_server["backend_details"]["vserver_name"])

        # 3. Send the migration request to ONTAP.
        try:
            dest_host = (
                dest_share_server.get("volume_placement")
                or dest_share_server["host"]
            )
            dest_pool = share_utils.extract_host(dest_host, level="pool")
            aggr_names = [dest_pool] if dest_pool else None

            result = dest_client.svm_migration_start(
                src_cluster_name, source_share_server_name,
                self._find_matching_aggregates(aggr_names),
                dest_ipspace=destination_ipspace)

            # 4. Read the job id and get the id of the migration.
            result_job = result.get("job", {})
            job_details = dest_client.get_job(result_job.get("uuid"))
            job_description = job_details.get('description')
            migration_uuid = job_description.split('/')[-1]
        except Exception:
            # As it failed, we must remove the ipspace, ports and broadcast
            # domain.
            dest_client.delete_ipspace(destination_ipspace)

            msg = _("Unable to start the migration for share server %s."
                    % source_share_server['id'])
            raise exception.NetAppException(msg)

        # 5. Returns migration data to be saved as backend details.
        server_info = {
            "backend_details": {
                na_utils.MIGRATION_OPERATION_ID_KEY: migration_uuid
            }
        }
        return server_info

    @na_utils.trace
    def share_server_migration_start(
            self, context, source_share_server, dest_share_server,
            share_intances, snapshot_instances):
        """Start share server migration.

        This method will choose the best migration strategy to perform the
        migration, based on the storage functionalities support.
        """
        src_backend_name = share_utils.extract_host(
            source_share_server['host'], level='backend_name')
        dest_backend_name = share_utils.extract_host(
            dest_share_server['host'], level='backend_name')
        dest_client = data_motion.get_client_for_backend(
            dest_backend_name, vserver_name=None)
        __, src_client = self._get_vserver(
            share_server=source_share_server, backend_name=src_backend_name)

        use_svm_migrate = (
            src_client.is_svm_migrate_supported()
            and dest_client.is_svm_migrate_supported())

        if use_svm_migrate:
            result = self._migration_start_using_svm_migrate(
                context, source_share_server, dest_share_server, src_client,
                dest_client)
        else:
            result = self._migration_start_using_svm_dr(
                source_share_server, dest_share_server)

        msg_args = {
            'src': source_share_server['id'],
            'dest': dest_share_server['id'],
            'migration_method': 'SVM Migrate' if use_svm_migrate else 'SVM DR'
        }
        msg = _('Starting share server migration from %(src)s to %(dest)s '
                'using %(migration_method)s as migration method.')
        LOG.info(msg, msg_args)

        return result

    def _get_snapmirror_svm(self, source_share_server, dest_share_server):
        dm_session = data_motion.DataMotionSession()
        try:
            snapmirrors = dm_session.get_snapmirrors_svm(
                source_share_server, dest_share_server)
        except netapp_api.NaApiError:
            msg_args = {
                'src': source_share_server['id'],
                'dest': dest_share_server['id']
            }
            msg = _("Could not retrieve snapmirrors between source "
                    "%(src)s and destination %(dest)s vServers.") % msg_args
            LOG.exception(msg)
            raise exception.NetAppException(message=msg)

        return snapmirrors

    @na_utils.trace
    def _share_server_migration_continue_svm_dr(
            self, source_share_server, dest_share_server):
        """Continues a share server migration using SVM DR."""
        snapmirrors = self._get_snapmirror_svm(source_share_server,
                                               dest_share_server)
        if not snapmirrors:
            msg_args = {
                'src': source_share_server['id'],
                'dest': dest_share_server['id']
            }
            msg = _("No snapmirror relationship was found between source "
                    "%(src)s and destination %(dest)s vServers.") % msg_args
            LOG.exception(msg)
            raise exception.NetAppException(message=msg)

        snapmirror = snapmirrors[0]
        in_progress_status = ['preparing', 'transferring', 'finalizing']
        mirror_state = snapmirror.get('mirror-state')
        status = snapmirror.get('relationship-status')
        if mirror_state != 'snapmirrored' and status in in_progress_status:
            LOG.debug("Data transfer still in progress.")
            return False
        elif mirror_state == 'snapmirrored' and status == 'idle':
            LOG.info("Source and destination vServers are now snapmirrored.")
            return True

        msg = _("Snapmirror is not ready yet. The current mirror state is "
                "'%(mirror_state)s' and relationship status is '%(status)s'.")
        msg_args = {
            'mirror_state': mirror_state,
            'status': status,
        }
        LOG.debug(msg, msg_args)
        return False

    @na_utils.trace
    def _share_server_migration_continue_svm_migrate(self, dest_share_server,
                                                     migration_id):
        """Continues the migration for a share server.

        :param dest_share_server: reference for the destination share server.
        :param migration_id: ID of the migration.
        """
        dest_client = data_motion.get_client_for_host(
            dest_share_server['host'])
        try:
            result = dest_client.svm_migration_get(migration_id)
        except netapp_api.NaApiError as e:
            msg = (_('Failed to continue the migration for share server '
                     '%(server_id)s. Reason: %(reason)s'
                     ) % {'server_id': dest_share_server['id'],
                          'reason': e.message}
                   )
            raise exception.NetAppException(message=msg)
        return (
            result.get("state") == na_utils.MIGRATION_STATE_READY_FOR_CUTOVER)

    @na_utils.trace
    def share_server_migration_continue(self, context, source_share_server,
                                        dest_share_server, share_instances,
                                        snapshot_instances):
        """Continues the migration of a share server."""
        # If the migration operation was started using SVM migrate, it
        # returned a migration ID to get information about the job afterwards.
        migration_id = self._get_share_server_migration_id(
            dest_share_server)

        # Checks the progress for a SVM migrate migration.
        if migration_id:
            return self._share_server_migration_continue_svm_migrate(
                dest_share_server, migration_id)

        # Checks the progress of a SVM DR Migration.
        return self._share_server_migration_continue_svm_dr(
            source_share_server, dest_share_server)

    def _setup_networking_for_destination_vserver(
            self, vserver_client, vserver_name, new_net_allocations):
        ipspace_name = vserver_client.get_vserver_ipspace(vserver_name)

        # NOTE(dviroel): Security service and NFS configuration should be
        # handled by SVM DR, so no changes will be made here.
        vlan = new_net_allocations[0]['segmentation_id']

        @utils.synchronized('netapp-VLAN-%s' % vlan, external=True)
        def setup_network_for_destination_vserver():
            self._setup_network_for_vserver(
                vserver_name, vserver_client, new_net_allocations,
                ipspace_name,
                enable_nfs=False,
                security_services=None)

        setup_network_for_destination_vserver()

    @na_utils.trace
    def _share_server_migration_complete_svm_dr(
            self, source_share_server, dest_share_server, src_vserver,
            src_client, share_instances, new_net_allocations):
        """Perform steps to complete the SVM DR migration.

        1. Do a last SnapMirror update.
        2. Quiesce, abort and then break the relationship.
        3. Stop the source vserver
        4. Configure network interfaces in the destination vserver
        5. Start the destinarion vserver
        6. Delete and release the snapmirror
        """
        dest_backend_name = share_utils.extract_host(
            dest_share_server['host'], level='backend_name')
        dest_vserver, dest_client = self._get_vserver(
            share_server=dest_share_server, backend_name=dest_backend_name)

        dm_session = data_motion.DataMotionSession()
        try:
            # 1. Start an update to try to get a last minute transfer before we
            # quiesce and break
            dm_session.update_snapmirror_svm(source_share_server,
                                             dest_share_server)
        except exception.StorageCommunicationException:
            # Ignore any errors since the current source may be unreachable
            pass

        try:
            # 2. Attempt to quiesce, abort and then break SnapMirror
            dm_session.quiesce_and_break_snapmirror_svm(source_share_server,
                                                        dest_share_server)
            # NOTE(dviroel): Lets wait until the destination vserver be
            # promoted to 'default' and state 'running', before starting
            # shutting down the source
            dm_session.wait_for_vserver_state(
                dest_vserver, dest_client, subtype='default',
                state='running', operational_state='stopped',
                timeout=(self.configuration.
                         netapp_server_migration_state_change_timeout))

            # 3. Stop source vserver
            src_client.stop_vserver(src_vserver)

            # 4. Setup network configuration
            self._setup_networking_for_destination_vserver(
                dest_client, dest_vserver, new_net_allocations)

            # 5. Start the destination.
            dest_client.start_vserver(dest_vserver)

        except Exception:
            # Try to recover source vserver
            try:
                src_client.start_vserver(src_vserver)
            except Exception:
                LOG.warning("Unable to recover source share server after a "
                            "migration failure.")
            # Destroy any snapmirror and make destination vserver to have its
            # subtype set to 'default'
            dm_session.cancel_snapmirror_svm(source_share_server,
                                             dest_share_server)
            # Rollback resources transferred to the destination
            for instance in share_instances:
                self._delete_share(instance, dest_vserver, dest_client,
                                   remove_export=False)

            msg_args = {
                'src': source_share_server['id'],
                'dest': dest_share_server['id'],
            }
            msg = _('Could not complete the migration between %(src)s and '
                    '%(dest)s vservers.') % msg_args
            raise exception.NetAppException(message=msg)

        # 6. Delete/release snapmirror
        dm_session.delete_snapmirror_svm(source_share_server,
                                         dest_share_server)

    @na_utils.trace
    def _share_server_migration_complete_svm_migrate(
            self, migration_id, dest_share_server):
        """Completes share server migration using SVM Migrate.

        1. Call functions to conclude the migration for SVM Migrate
        2. Waits until the job gets a success status
        3. Wait until the migration cancellation reach the desired status
        """
        dest_client = data_motion.get_client_for_host(
            dest_share_server['host'])

        try:
            # Triggers the migration completion.
            job = dest_client.svm_migrate_complete(migration_id)
            job_id = self._get_job_uuid(job)

            # Wait until the job is successful.
            self._wait_for_operation_status(
                job_id, dest_client.get_job)

            # Wait until the migration is entirely finished.
            self._wait_for_operation_status(
                migration_id, dest_client.svm_migration_get,
                desired_status=na_utils.MIGRATION_STATE_MIGRATE_COMPLETE)
        except exception.NetAppException:
            msg = _(
                "Failed to complete the migration for "
                "share server %s.") % dest_share_server['id']
            raise exception.NetAppException(msg)

    @na_utils.trace
    def share_server_migration_complete(self, context, source_share_server,
                                        dest_share_server, share_instances,
                                        snapshot_instances, new_network_alloc):
        """Completes share server migration.

        1. Call functions to conclude the migration for SVM DR or SVM Migrate
        2. Build the list of export_locations for each share
        3. Release all resources from the source share server
        """
        src_backend_name = share_utils.extract_host(
            source_share_server['host'], level='backend_name')
        src_vserver, src_client = self._get_vserver(
            share_server=source_share_server, backend_name=src_backend_name)
        src_ipspace_name = src_client.get_vserver_ipspace(src_vserver)
        dest_backend_name = share_utils.extract_host(
            dest_share_server['host'], level='backend_name')

        migration_id = self._get_share_server_migration_id(dest_share_server)

        share_server_to_get_vserver_name_from = (
            source_share_server if migration_id else dest_share_server)

        dest_vserver, dest_client = self._get_vserver(
            share_server=share_server_to_get_vserver_name_from,
            backend_name=dest_backend_name)

        server_backend_details = {}
        # 1. Call functions to conclude the migration for SVM DR or SVM
        # Migrate.
        if migration_id:
            self._share_server_migration_complete_svm_migrate(
                migration_id, dest_share_server)

            server_backend_details = source_share_server['backend_details']

            # If there are new network allocations to be added, do so, and add
            # them to the share server's backend details.
            if dest_share_server['network_allocations']:
                # Teardown the current network allocations
                current_network_interfaces = (
                    dest_client.list_network_interfaces())

                # Need a cluster client to be able to remove the current
                # network interfaces
                dest_cluster_client = data_motion.get_client_for_host(
                    dest_share_server['host'])
                for interface_name in current_network_interfaces:
                    dest_cluster_client.delete_network_interface(
                        src_vserver, interface_name)
                self._setup_networking_for_destination_vserver(
                    dest_client, src_vserver, new_network_alloc)

                server_backend_details.pop('ports', None)
                ports = {}
                for allocation in dest_share_server['network_allocations']:
                    ports[allocation['id']] = allocation['ip_address']
                server_backend_details['ports'] = jsonutils.dumps(ports)

            # Delete ipspace on source cluster when possible
            src_cluster_client = data_motion.get_client_for_host(
                source_share_server['host'])

            def _delete_ipspace_and_vlan():
                src_ipspace = src_cluster_client.get_ipspaces(
                    src_ipspace_name)[0]
                ports = src_ipspace['ports']
                broadcast_domains = src_ipspace['broadcast-domains']
                ipspace_deleted = src_cluster_client.delete_ipspace(
                    src_ipspace_name)
                if not ipspace_deleted:
                    ports = src_cluster_client.get_degraded_ports(
                        broadcast_domains, src_ipspace_name)
                self._delete_port_vlans(src_cluster_client, ports)

            try:
                _delete_ipspace_and_vlan()
            except Exception as e:
                msg = _('Could not delete ipspace %s on SVM migration '
                        'source. Reason: %s') % (src_ipspace_name, e)
                LOG.warning(msg)
        else:
            self._share_server_migration_complete_svm_dr(
                source_share_server, dest_share_server, src_vserver,
                src_client, share_instances, new_network_alloc)

        # 2. Build a dict with shares/snapshot location updates.
        # NOTE(dviroel): For SVM DR, the share names aren't modified, only the
        # export_locations are updated due to network changes.
        share_updates = {}
        for instance in share_instances:
            # Get the volume to find out the associated aggregate
            # Update post-migration info that can't be replicated
            try:
                share_name = self._get_backend_share_name(instance['id'])
                volume = dest_client.get_volume(share_name)
                dest_aggregate = volume.get('aggregate')

                if not migration_id:
                    # Update share attributes according with share extra specs.
                    self._update_share_attributes_after_server_migration(
                        instance, src_client, dest_aggregate, dest_client)
            except Exception:
                msg_args = {
                    'src': source_share_server['id'],
                    'dest': dest_share_server['id'],
                }
                msg = _('Could not complete the migration between %(src)s and '
                        '%(dest)s vservers. One of the shares was not found '
                        'in the destination vserver.') % msg_args
                raise exception.NetAppException(message=msg)

            if migration_id and volume.get('type') != 'dp':
                # SCI: SVM Migrate copies the volume as-is (including dedup
                # and compression state); only reconcile cross_volume_dedupe
                # so the policy follows the share metadata instead of the
                # source SVM's historical state. DP volumes are SnapMirror
                # destinations and cannot change efficiency during transfer.
                try:
                    current = dest_client.get_volume_efficiency_status(
                        share_name)
                    dest_client.update_volume_efficiency_attributes(
                        share_name,
                        current.get('dedupe', False),
                        current.get('compression', False),
                        **self._get_cross_volume_dedupe_options(instance))
                except Exception as e:
                    LOG.warning(
                        'Could not reconcile efficiency for volume %s '
                        'after server migration: %s', share_name, e)

            new_share_data = {
                'pool_name': volume.get('aggregate')
            }

            share_host = instance['host']

            # If using SVM migrate, must already ensure the export policies
            # using the new host information.
            if migration_id:
                old_aggregate = share_host.split('#')[1]
                share_host = share_host.replace(
                    old_aggregate, dest_aggregate)

            try:
                export_locations = self._create_export(
                    instance, dest_share_server, dest_vserver, dest_client,
                    clear_current_export_policy=False,
                    ensure_share_already_exists=True,
                    share_host=share_host)
            except netapp_api.NaApiError as e:
                LOG.warning("Could not create export for share %s. Reason: %s",
                            instance['id'], e)
                export_locations = None
            new_share_data.update({'export_locations': export_locations})

            share_updates.update({instance['id']: new_share_data})

        # NOTE(dviroel): Nothing to update in snapshot instances since the
        # provider location didn't change.

        # NOTE(carloss): as SVM DR works like a replica, we must delete the
        # source shares after the migration. In case of SVM Migrate, the shares
        # were moved to the destination, so there's no need to remove them.
        # Then, we need to delete the source server
        if not migration_id:
            # 3. Release source share resources.
            for instance in share_instances:
                self._delete_share(instance, src_vserver, src_client,
                                   remove_export=True)

        # NOTE(dviroel): source share server deletion must be triggered by
        # the manager after finishing the migration
        LOG.info('Share server migration completed.')
        return {
            'share_updates': share_updates,
            'server_backend_details': server_backend_details
        }

    @na_utils.trace
    def _get_share_server_migration_id(self, dest_share_server):
        return dest_share_server['backend_details'].get(
            na_utils.MIGRATION_OPERATION_ID_KEY)

    @na_utils.trace
    def _migration_cancel_using_svm_dr(
            self, source_share_server, dest_share_server, shares):
        """Cancel a share server migration that is using SVM DR."""
        dm_session = data_motion.DataMotionSession()
        dest_backend_name = share_utils.extract_host(dest_share_server['host'],
                                                     level='backend_name')
        dest_vserver, dest_client = self._get_vserver(
            share_server=dest_share_server, backend_name=dest_backend_name)

        try:
            snapmirrors = self._get_snapmirror_svm(source_share_server,
                                                   dest_share_server)
            if snapmirrors:
                dm_session.cancel_snapmirror_svm(source_share_server,
                                                 dest_share_server)
            # Do a simple volume cleanup in the destination vserver
            for instance in shares:
                self._delete_share(instance, dest_vserver, dest_client,
                                   remove_export=False)

        except Exception:
            msg_args = {
                'src': source_share_server['id'],
                'dest': dest_share_server['id'],
            }
            msg = _('Unable to cancel SnapMirror relationship between %(src)s '
                    'and %(dest)s vservers.') % msg_args
            raise exception.NetAppException(message=msg)

    @na_utils.trace
    def _migration_cancel_using_svm_migrate(self, migration_id,
                                            dest_share_server):
        """Cancel a share server migration that is using SVM migrate.

        1. Gets information about the migration
        2. Pauses the migration, as it can't be cancelled without pausing
        3. Ask to ONTAP to actually cancel the migration
        """

        # 1. Gets information about the migration.
        dest_client = data_motion.get_client_for_host(
            dest_share_server['host'])
        migration_information = dest_client.svm_migration_get(migration_id)

        # Gets the ipspace that was created so we can delete it if it's not
        # being used anymore.
        dest_ipspace_name = (
            migration_information["destination"]["ipspace"]["name"])

        # 2. Pauses the migration.
        try:
            # Request the migration to be paused and wait until the job is
            # successful.
            job = dest_client.svm_migrate_pause(migration_id)
            job_id = self._get_job_uuid(job)
            self._wait_for_operation_status(job_id, dest_client.get_job)

            # Wait until the migration get actually paused.
            self._wait_for_operation_status(
                migration_id, dest_client.svm_migration_get,
                desired_status=na_utils.MIGRATION_STATE_MIGRATE_PAUSED)
        except exception.NetAppException:
            msg = _("Failed to pause the share server migration.")
            raise exception.NetAppException(message=msg)

        try:
            # 3. Ask to ONTAP to actually cancel the migration.
            job = dest_client.svm_migrate_cancel(migration_id)
            job_id = self._get_job_uuid(job)
            self._wait_for_operation_status(
                job_id, dest_client.get_job)
        except exception.NetAppException:
            msg = _("Failed to cancel the share server migration.")
            raise exception.NetAppException(message=msg)

        # TODO(chuan) Wait until the ipspace is not being used by vserver
        # anymore, which is not deleted immediately after migration
        # cancelled.
        dest_client.delete_ipspace(dest_ipspace_name)
        network_info = dest_share_server.get('network_allocations')
        vlan = network_info[0]['segmentation_id'] if network_info else None
        if vlan:
            port = None
            for node in dest_client.list_cluster_nodes():
                port = port or self._get_node_data_port(node)
                dest_client.delete_vlan(node, port, vlan)

        return

    @na_utils.trace
    def share_server_migration_cancel(self, context, source_share_server,
                                      dest_share_server, shares, snapshots):
        """Send the request to cancel the SVM migration."""

        migration_id = self._get_share_server_migration_id(dest_share_server)

        if migration_id:
            return self._migration_cancel_using_svm_migrate(
                migration_id, dest_share_server)

        self._migration_cancel_using_svm_dr(
            source_share_server, dest_share_server, shares)

        LOG.info('Share server migration was cancelled.')

    @na_utils.trace
    def share_server_migration_get_progress(self, context, src_share_server,
                                            dest_share_server, shares,
                                            snapshots):
        """Compare source SVM total shares size with the destination SVM.

        1. Gets the total size of the source SVM shares
        2. Gets the total size of the destination SVM shares
        3. Return the progress up to 99%, because 100% migration will be
        returned when SVM migration phase 1 is finished.
        """

        # Get the total size of the source share server shares.
        src_shares_total_size = 0
        for instance in shares:
            src_shares_total_size = (
                src_shares_total_size + instance.get('size', 0))

        if src_shares_total_size > 0:
            # Destination share server has the same name as the source share
            # server.
            dest_share_server_name = self._get_vserver_name(
                dest_share_server['source_share_server_id'])

            # Get current volume total size in the destination SVM.
            dest_shares_total_size = self._client.get_svm_volumes_total_size(
                dest_share_server_name)

            # The 100% progress will be return only when the SVM migration
            # phase 1 is completed. 99% is an arbitrary number.
            total_progress = (
                (99 * dest_shares_total_size) / src_shares_total_size)

            return {'total_progress': round(total_progress)}

        return {'total_progress': 0}

    def _update_share_attributes_after_server_migration(
            self, src_share_instance, src_client, dest_aggregate, dest_client):
        """Updates destination share instance with share type extra specs."""
        extra_specs = share_types.get_extra_specs_from_share(
            src_share_instance)
        provisioning_options = self._get_provisioning_options(extra_specs)
        volume_name = self._get_backend_share_name(src_share_instance['id'])
        # NOTE(dviroel): Need to retrieve current autosize attributes since
        # they aren't being updated by SVM DR.
        autosize_attrs = src_client.get_volume_autosize_attributes(volume_name)
        # NOTE(dviroel): In order to modify maximum and minimum size, we must
        # convert from Kbytes to bytes.
        for key in ('minimum-size', 'maximum-size'):
            autosize_attrs[key] = int(autosize_attrs[key]) * units.Ki
        provisioning_options['autosize_attributes'] = autosize_attrs
        # NOTE(dviroel): SVM DR already creates a copy of the snapshot policies
        # at the destination, using a different name. If we update the snapshot
        # policy in these volumes, might end up with an error if the policy
        # still does not exist in the destination cluster. Administrators will
        # have the opportunity to add the snapshot policy after a successful
        # migration.
        provisioning_options.pop('snapshot_policy', None)
        # SCI: Apply cross_volume_dedupe metadata to the destination volume.
        provisioning_options.update(
            self._get_cross_volume_dedupe_options(src_share_instance))

        # Modify volume to match extra specs
        dest_client.modify_volume(dest_aggregate, volume_name,
                                  **provisioning_options)

    def validate_provisioning_options_for_share(self, provisioning_options,
                                                extra_specs=None,
                                                qos_specs=None,
                                                qos_type_specs=None):
        if provisioning_options.get('adaptive_qos_policy_group') is not None:
            msg = _("The extra spec 'adaptive_qos_policy_group' is not "
                    "supported by backends configured with "
                    "'driver_handles_share_server' == True mode.")
            raise exception.NetAppException(msg)

        if (self.configuration.netapp_enable_logical_space_reporting and
                not provisioning_options.get('thin_provisioned')):
            msg = _("Logical space reporting is only available if thin "
                    "provisioning is enabled. Set 'thin_provisioning=True' "
                    "in your provisioning options")
            raise exception.NetAppException(msg)

        (super(NetAppCmodeMultiSVMFileStorageLibrary, self)
         .validate_provisioning_options_for_share(
            provisioning_options,
            extra_specs=extra_specs,
            qos_specs=qos_specs,
            qos_type_specs=qos_type_specs))

    def _get_different_keys_for_equal_ss_type(self, current_sec_service,
                                              new_sec_service):
        different_keys = []

        valid_keys = ['dns_ip', 'server', 'domain', 'user', 'password',
                      'ou', 'default_ad_site']
        for key, value in current_sec_service.items():
            if (current_sec_service[key] != new_sec_service[key]
                    and key in valid_keys):
                different_keys.append(key)

        return different_keys

    def _is_security_service_valid(self, security_service):
        mandatory_params = {
            'ldap': ['user', 'password'],
            'active_directory': ['dns_ip', 'domain', 'user', 'password'],
            'kerberos': ['dns_ip', 'domain', 'user', 'password', 'server'],
        }
        ss_type = security_service['type']
        if ss_type == 'ldap':
            ad_domain = security_service.get('domain')
            ldap_servers = security_service.get('server')
            if not (ad_domain or ldap_servers):
                msg = _("LDAP security service must have either 'server' or "
                        "'domain' parameters. Use 'server' for Linux/Unix "
                        "LDAP servers or 'domain' for Active Directory LDAP "
                        "server.")
                LOG.error(msg)
                return False
            if ad_domain:
                # AD-domain LDAP binds via the SVM's AD join, not a password.
                mandatory_params['ldap'] = ['user']

        if ss_type == 'active_directory':
            server = security_service.get('server')
            default_ad_site = security_service.get('default_ad_site')
            if server and default_ad_site:
                msg = _("Active directory security service must not have "
                        "both 'server' and 'default_ad_site' parameters.")
                LOG.error(msg)
                return False

        if not all([security_service[key] is not None
                    for key in mandatory_params[ss_type]]):
            msg = _("The security service %s does not have all the "
                    "parameters needed to used by the share driver."
                    ) % security_service['id']
            LOG.error(msg)
            return False

        return True

    def update_share_server_security_service(self, context, share_server,
                                             network_info,
                                             new_security_service,
                                             current_security_service=None):
        current_type = (
            current_security_service['type'].lower()
            if current_security_service else '')
        new_type = new_security_service['type'].lower()

        vserver_name, vserver_client = self._get_vserver(
            share_server=share_server)

        # Check if this update is supported by our driver
        if not self.check_update_share_server_security_service(
                context, share_server, network_info, new_security_service,
                current_security_service=current_security_service):
            msg = _("The requested security service update is not supported "
                    "by the NetApp driver.")
            LOG.error(msg)
            raise exception.NetAppException(msg)

        if current_security_service is None:
            ldap_client = None
            if new_security_service['type'].lower() == 'ldap':
                ldap_client = self._get_ldap_rest_client(vserver_name)
            self._client.setup_security_services(
                [new_security_service],
                vserver_client,
                vserver_name,
                self.configuration.netapp_cifs_aes_encryption,
                ldap_client=ldap_client)
            LOG.info("A new security service configuration was added to share "
                     "server '%(share_server_id)s'",
                     {'share_server_id': share_server['id']})
            return

        different_keys = self._get_different_keys_for_equal_ss_type(
            current_security_service, new_security_service)
        if not different_keys:
            msg = _("The former and the latter security services are "
                    "equal. Nothing to do.")
            LOG.debug(msg)
            return

        if 'dns_ip' in different_keys:
            dns_ips = set()
            domains = set()
            # Read all dns-ips and domains from other security services
            for sec_svc in network_info[0]['security_services']:
                if sec_svc['type'] == current_type:
                    # skip the one that we are replacing
                    continue
                if sec_svc.get('dns_ip') is not None:
                    for dns_ip in sec_svc['dns_ip'].split(','):
                        dns_ips.add(dns_ip.strip())
                if sec_svc.get('domain') is not None:
                    domains.add(sec_svc['domain'])
            # Merge with the new dns configuration
            if new_security_service.get('dns_ip') is not None:
                for dns_ip in new_security_service['dns_ip'].split(','):
                    dns_ips.add(dns_ip.strip())
            if new_security_service.get('domain') is not None:
                domains.add(new_security_service['domain'])

            # Update vserver DNS configuration
            vserver_client.update_dns_configuration(dns_ips, domains)

        if new_type == 'kerberos':
            if 'server' in different_keys:
                # NOTE(dviroel): Only IPs will be updated here, new principals
                # won't be configured here. It is expected that only the IP was
                # changed, but the KDC remains the same.
                LOG.debug('Updating kerberos realm on NetApp backend.')
                vserver_client.update_kerberos_realm(new_security_service)

        elif new_type == 'active_directory':
            vserver_client.modify_active_directory_security_service(
                vserver_name, different_keys, new_security_service,
                current_security_service)
        else:
            # Secure LDAP (LDAPS + signing) is REST-only; force a REST client
            # so this works on netapp_use_legacy_client (ZAPI) backends too.
            ldap_client = self._get_ldap_rest_client(vserver_name)
            ldap_client.modify_ldap(new_security_service,
                                    current_security_service)

        LOG.info("Security service configuration was updated for share server "
                 "'%(share_server_id)s'",
                 {'share_server_id': share_server['id']})

    def check_update_share_server_security_service(
            self, context, share_server, network_info,
            new_security_service, current_security_service=None):
        current_type = (
            current_security_service['type'].lower()
            if current_security_service else '')

        if not self._is_security_service_valid(new_security_service):
            self.message_api.create(
                context,
                message_field.Action.ADD_UPDATE_SECURITY_SERVICE,
                new_security_service['project_id'],
                resource_type=message_field.Resource.SECURITY_SERVICE,
                resource_id=new_security_service['id'],
                detail=(message_field.Detail
                        .UNSUPPORTED_ADD_UDPATE_SECURITY_SERVICE))
            return False

        if current_security_service:
            if current_type != 'ldap':
                # NOTE(dviroel): We don't support domain/realm updates for
                # Kerberos security service, because it might require a new SPN
                # to be created and to destroy the old one, thus disrupting all
                # shares hosted by this share server. Same issue can happen
                # with AD domain modifications.
                if (current_security_service['domain'].lower() !=
                        new_security_service['domain'].lower()):
                    msg = _("Currently the driver does not support updates "
                            "in the security service 'domain'.")
                    LOG.info(msg)
                    return False
        return True

    def check_update_share_server_network_allocations(
            self, context, share_server, current_network_allocations,
            new_share_network_subnet, security_services, share_instances,
            share_instances_rules):
        """Check if new network configuration is valid."""
        LOG.debug('Checking if network configuration is valid to update share'
                  'server %s.', share_server['id'])
        # Get segmentation_id from current allocations to check if added
        # subnet is in the same network segment as the others.
        ref_subnet = current_network_allocations['subnets'][0]
        ref_subnet_allocation = ref_subnet['network_allocations'][0]
        seg_id = ref_subnet_allocation['segmentation_id']
        new_subnet_seg_id = new_share_network_subnet['segmentation_id']
        network_info = [dict(segmentation_id=seg_id),
                        dict(segmentation_id=new_subnet_seg_id)]
        is_valid_configuration = True
        try:
            self._validate_network_type([new_share_network_subnet])
            self._validate_share_network_subnets(network_info)
        except exception.NetworkBadConfigurationException as e:
            LOG.error('Invalid share server network allocation. %s', e)
            is_valid_configuration = False

        return is_valid_configuration

    def _build_model_update(self, current_network_allocations,
                            new_network_allocations, export_locations=None):
        """Updates server details for a new set of network allocations"""
        ports = {}
        for subnet in current_network_allocations['subnets']:
            for alloc in subnet['network_allocations']:
                ports[alloc['id']] = alloc['ip_address']

        for alloc in new_network_allocations['network_allocations']:
            ports[alloc['id']] = alloc['ip_address']

        model_update = {'server_details': {'ports': jsonutils.dumps(ports)}}
        if export_locations:
            model_update.update({'share_updates': export_locations})

        return model_update

    def update_share_server_network_allocations(
            self, context, share_server, current_network_allocations,
            new_network_allocations, security_services, shares, snapshots):
        """Update network allocations for the share server."""
        vserver_name = self._get_vserver_name(share_server['id'])
        vserver_client = self._get_api_client(vserver=vserver_name)
        ipspace_name = self._client.get_vserver_ipspace(vserver_name)
        network_info = [new_network_allocations]

        LOG.debug('Adding new subnet allocations to share server %s',
                  share_server['id'])
        try:
            self._setup_network_for_vserver(
                vserver_name, vserver_client, network_info, ipspace_name,
                enable_nfs=False, security_services=None, nfs_config=None)
        except Exception as e:
            with excutils.save_and_reraise_exception():
                LOG.error("Failed to update vserver network configuration.")
                updates = self._build_model_update(
                    current_network_allocations, new_network_allocations,
                    export_locations=None)
                e.detail_data = updates

        updated_export_locations = {}
        for share in shares:
            if share["replica_state"] in (None,
                                          constants.REPLICA_STATE_ACTIVE):
                host = share['host']
                export_locations = self._create_export(
                    share, share_server, vserver_name, vserver_client,
                    clear_current_export_policy=False,
                    ensure_share_already_exists=True,
                    share_host=host)
                updated_export_locations.update(
                    {share['id']: export_locations})

        updates = self._build_model_update(
            current_network_allocations, new_network_allocations,
            updated_export_locations)
        return updates

    def _get_backup_vserver(self, backup, share_server=None):
        backend_name = self._get_backend(backup)
        backend_config = data_motion.get_backend_configuration(backend_name)
        des_cluster_api_client = self._get_api_client_for_backend(
            backend_name)

        aggr_list = des_cluster_api_client.list_non_root_aggregates()
        aggr_pattern = (backend_config.
                        netapp_aggregate_name_search_pattern)
        if aggr_pattern:
            aggr_matching_list = [
                element for element in aggr_list if re.search(aggr_pattern,
                                                              element)
            ]
            aggr_list = aggr_matching_list
        share_server_id = share_server['id']
        des_vserver = f"{Backup.DES_VSERVER_PREFIX.value}_{share_server_id}"
        LOG.debug("Creating vserver %s:", des_vserver)
        try:
            des_cluster_api_client.create_vserver(
                des_vserver,
                None,
                None,
                aggr_list,
                'Default',
                client_cmode_rest.DEFAULT_SECURITY_CERT_EXPIRE_DAYS,
            )
        except netapp_api.NaApiError as e:
            with excutils.save_and_reraise_exception() as exc_context:
                if 'already used' in e.message:
                    exc_context.reraise = False
        return des_vserver

    def _delete_backup_vserver(self, backup, des_vserver):
        """Delete the vserver """

        backend_name = self._get_backend(backup)
        des_vserver_client = self._get_api_client_for_backend(
            backend_name, vserver=des_vserver)
        try:
            des_cluster_api_client = self._get_api_client_for_backend(
                backend_name)
            des_cluster_api_client.delete_vserver(des_vserver,
                                                  des_vserver_client)
        except exception.NetAppException as e:
            with excutils.save_and_reraise_exception() as exc_context:
                if 'has shares' in e.msg:
                    exc_context.reraise = False

    def _check_data_lif_count_limit_reached_for_ha_pair(self, client):
        ha_pair = {node: client.get_storage_failover_partner(node)
                   for node in client.list_cluster_nodes()}
        # TODO(agireesh): Get the data LIFs details for node using REST call
        # The 'get_data_lif_details_for_nodes' method is missing for REST
        # workflow because there is no REST available to retrieve the data
        # LIF's capacity and details for the nodes. Filed the RFE on ONTAP
        # to implement the corresponding REST, and once it is available, the
        # REST workflow will be added as part of the fix (bug #2100673).
        lif_info_for_node = client.get_data_lif_details_for_nodes()
        lif_info_dict = {info['node']: info for info in lif_info_for_node}

        for node, ha_partner in ha_pair.items():
            if node in lif_info_dict:
                data_lif_count = int(lif_info_dict[node].get(
                    'count-for-node', 0)
                )
                lif_limit_for_node = int(lif_info_dict[node].get(
                    'limit-for-node')
                )
                migratable_data_lifs = (
                    client.get_migratable_data_lif_for_node(ha_partner)
                )
                expected_lif_count_after_failover = (
                    data_lif_count + len(migratable_data_lifs)
                )
                if expected_lif_count_after_failover > lif_limit_for_node:
                    msg_args = {
                        'data_lif': expected_lif_count_after_failover,
                        'lif_limit': lif_limit_for_node,
                    }
                    msg = _("If a partner node fails, the number of data LIFs"
                            " {%(data_lif)s} will exceed the node's maximum "
                            "data LIF limit {%(lif_limit)s}") % msg_args
                    LOG.error(msg)
                    raise exception.NetAppException(msg)

    @na_utils.trace
    def _get_vserver_custom_ipspace(self, client, vserver):
        """Get the custom IPspace name for a Vserver, if any."""
        ipspaces = client.get_ipspaces(vserver_name=vserver)
        if ipspaces:
            return ipspaces[0]['ipspace']
        return None

    @na_utils.trace
    def _delete_vserver_custom_ipspace(self, client, ipspace_name):
        """Delete a custom IPspace and clean up its ports."""
        ipspace = client.get_ipspaces(ipspace_name=ipspace_name)
        if not ipspace:
            return

        ipspace_deleted = client.delete_ipspace(ipspace_name)
        if ipspace_deleted:
            # delete_ipspace() already removed the ipspace's ports and
            # broadcast domains as part of its own cleanup.
            return

        ports = set(client.get_degraded_ports(
            ipspace['broadcast-domains'], ipspace_name))
        self._delete_port_vlans(client, ports)

    @na_utils.trace
    def delete_share_server_replica(self, context, share_server_replica,
                                    share_server_replica_list,
                                    protected_share_instances=None):
        """Delete a share server replica on the backend.

        Remove the replication relationship and clean up all destination
        objects.
        Return None or any exception raised will set the share server
        replica's ``status`` to ``'error_deleting'`` and its
        ``replica_state`` to ``'error'``.
        """
        dm_session = data_motion.DataMotionSession()

        dest_share_server = share_server_replica['share_server']

        dest_backend_name = share_utils.extract_host(
            dest_share_server['host'], level='backend_name')
        try:
            dest_vserver, _dest_client = self._get_vserver(
                share_server=dest_share_server,
                backend_name=dest_backend_name)
        except exception.VserverNotFound:
            dest_vserver = (share_server_replica.get('backend_details') or
                            {}).get('vserver_name', '<unknown>')
            LOG.info('Destination SVM %(dest)s not found on backend '
                     '%(backend)s; share server replica already deleted.',
                     {'dest': dest_vserver, 'backend': dest_backend_name})
            return
        except exception.VserverNotSpecified:
            LOG.info(
                'Destination share server has no vserver in its backend '
                'details; it was likely created incompletely, so there '
                'is nothing to clean up on backend %(backend)s.',
                {'backend': dest_backend_name})
            return

        active_replica = self.find_active_replica(share_server_replica_list)
        share_server = active_replica['share_server']
        src_backend_name = share_utils.extract_host(
            share_server['host'], level='backend_name')
        src_vserver, _src_client = self._get_vserver(
            share_server=share_server, backend_name=src_backend_name)

        # The SVM cleanup below (volume/CIFS/peer deletes) is REST-only. Use
        # _get_vserver above only to resolve/validate the vservers, then force
        # REST clients so this works on backends configured with
        # netapp_use_legacy_client (ZAPI).
        dest_client = data_motion.get_client_for_backend(
            dest_backend_name, vserver_name=dest_vserver,
            force_rest_client=True)
        src_client = data_motion.get_client_for_backend(
            src_backend_name, vserver_name=src_vserver,
            force_rest_client=True)

        LOG.debug('Deleting share server replica from source SVM %(src)s '
                  'to destination SVM %(dest)s.',
                  {'src': src_vserver, 'dest': dest_vserver})

        # Delete SVM SnapMirror relationship on destination cluster.
        try:
            dm_session.delete_svm_snapmirror_relationship(
                share_server, dest_share_server)
        except Exception:
            msg = _('Failed to delete SVM SnapMirror relationship on '
                    'destination vserver %s.') % dest_vserver
            LOG.exception(msg)
            raise

        # NOTE: SM-as does not support SnapMirror "break" (ONTAP error
        # 23003190), so the SVM-DR-style convert-to-default-subtype step is
        # intentionally skipped. The dp-destination SVM is deleted directly
        # below, which is the correct SM-as teardown.

        # FlexClone cleanup on destination SVM.
        try:
            self._cleanup_flexclones_on_svm(dest_vserver, dest_client)
            LOG.info('Completed FlexClone cleanup on destination SVM '
                     '%(dest)s.', {'dest': dest_vserver})
        except Exception:
            LOG.exception('Failed to clean up FlexClones on SVM %s.',
                          dest_vserver)

        # FlexVol volume cleanup on destination SVM.
        try:
            self._cleanup_data_volumes_on_svm(dest_vserver, dest_client)
            LOG.info('Completed data volume cleanup on destination SVM '
                     '%(dest)s.', {'dest': dest_vserver})
        except Exception:
            LOG.exception('Failed to clean up data volumes on SVM %s.',
                          dest_vserver)

        # CIFS force-delete on destination SVM.
        try:
            self._delete_cifs_service_force(dest_vserver, dest_client)
            LOG.info('Force-deleted CIFS service on destination SVM '
                     '%(dest)s.', {'dest': dest_vserver})
        except Exception:
            LOG.exception('Failed to force-delete CIFS service on SVM %s.',
                          dest_vserver)

        # SVM peer delete.
        try:
            self._delete_svm_peer(
                src_vserver, dest_vserver, src_client, dest_client)
            LOG.info('Deleted SVM peer between source %(src)s and '
                     'destination %(dest)s.',
                     {'src': src_vserver, 'dest': dest_vserver})
        except Exception:
            LOG.exception('Failed to delete SVM peer between %(src)s and '
                          '%(dest)s.', {'src': src_vserver,
                                        'dest': dest_vserver})

        # Fetch destination SVM's custom IPspace name before it is deleted.
        dest_cluster_client = data_motion.get_client_for_backend(
            dest_backend_name, force_rest_client=True)
        dest_ipspace_name = None
        try:
            dest_ipspace_name = self._get_vserver_custom_ipspace(
                dest_cluster_client, dest_vserver)
        except Exception:
            LOG.exception('Failed to fetch IPspace info for destination '
                          'SVM %s.', dest_vserver)

        # Destination SVM delete.
        try:
            dest_vserver_client = data_motion.get_client_for_backend(
                dest_backend_name, vserver_name=dest_vserver,
                force_rest_client=True)
            dest_cluster_client.delete_vserver(
                dest_vserver, dest_vserver_client)
            LOG.info('Deleted destination SVM %(dest)s.',
                     {'dest': dest_vserver})
        except Exception:
            LOG.exception('Failed to delete destination SVM %s.',
                          dest_vserver)
            raise

        # Destination IPspace delete.
        if dest_ipspace_name:
            try:
                self._delete_vserver_custom_ipspace(
                    dest_cluster_client, dest_ipspace_name)
                LOG.info('Deleted custom IPspace %(ipspace)s for '
                         'destination SVM %(dest)s.',
                         {'ipspace': dest_ipspace_name,
                          'dest': dest_vserver})
            except Exception:
                LOG.exception('Failed to delete custom IPspace '
                              '%(ipspace)s for destination SVM %(dest)s.',
                              {'ipspace': dest_ipspace_name,
                               'dest': dest_vserver})

        LOG.debug('Successfully deleted share server replica (SVM %s).',
                  dest_vserver)

    @na_utils.trace
    def _cleanup_flexclones_on_svm(self, vserver_name, client):
        """Delete all FlexClone volumes on the SVM."""
        flexclones = client._get_volumes_on_svm(
            vserver_name, is_root=False, is_flexclone=True)
        if not flexclones:
            LOG.debug('No FlexClone volumes found on SVM %(svm)s.',
                      {'svm': vserver_name})
            return

        clone_uuids = [vol['uuid'] for vol in flexclones]
        client.delete_volumes_by_uuids(clone_uuids)

    @na_utils.trace
    def _cleanup_data_volumes_on_svm(self, vserver_name, client):
        """Delete all non-root data volumes on the destination SVM."""
        volumes = client._get_volumes_on_svm(vserver_name, is_root=False)
        if not volumes:
            LOG.debug('No data volumes found on SVM %(svm)s.',
                      {'svm': vserver_name})
            return

        vol_uuids = [vol['uuid'] for vol in volumes]
        LOG.debug('Deleting %(count)d data volume(s) on SVM %(svm)s.',
                  {'count': len(vol_uuids), 'svm': vserver_name})
        client.delete_volumes_by_uuids(vol_uuids)

    @na_utils.trace
    def _delete_cifs_service_force(self, vserver_name, client):
        """Force-delete CIFS service on the destination SVM."""
        client.delete_cifs_service_force(vserver_name)

    @na_utils.trace
    def _delete_svm_peer(self, src_vserver, dest_vserver,
                         src_client, dest_client):
        """Delete SVM peer relationships between source and destination."""
        peers = dest_client.get_vserver_peers(
            vserver_name=dest_vserver, peer_vserver_name=src_vserver)
        if not peers:
            LOG.info('No SVM peer relationship found between %(dest)s '
                     'and %(src)s.',
                     {'dest': dest_vserver, 'src': src_vserver})
            return

        try:
            dest_client.delete_vserver_peer(dest_vserver, src_vserver)
        except netapp_api.NaApiError:
            LOG.info('SVM peer between %(dest)s and %(src)s already '
                     'removed.', {'dest': dest_vserver,
                                  'src': src_vserver})

    @na_utils.trace
    def _resolve_replica_pair_endpoints(self, source_share_server,
                                        dest_share_server):
        """Returns the vservers and cluster clients of a replica pair."""
        src_vserver = (source_share_server.get('backend_details') or
                       {}).get('vserver_name')
        dest_vserver = (dest_share_server.get('backend_details') or
                        {}).get('vserver_name')

        if not src_vserver or not dest_vserver:
            msg = _('Cannot resolve share server replica endpoints: '
                    'vserver name is absent in backend details '
                    '(src=%(src)s, dest=%(dest)s).') % {
                        'src': src_vserver, 'dest': dest_vserver}
            raise exception.NetAppException(message=msg)

        src_backend_name = share_utils.extract_host(
            source_share_server['host'], level='backend_name')
        dest_backend_name = share_utils.extract_host(
            dest_share_server['host'], level='backend_name')

        src_cluster_client = data_motion.get_client_for_backend(
            src_backend_name, force_rest_client=True)
        dest_cluster_client = data_motion.get_client_for_backend(
            dest_backend_name, force_rest_client=True)

        return (src_vserver, dest_vserver, src_cluster_client,
                dest_cluster_client)

    @na_utils.trace
    def _map_volume_names_to_instance_ids(self, protected_share_instances):
        """Maps backend volume names to their share instance IDs."""
        return {
            self._get_backend_share_name(i['id']): i['id']
            for i in (protected_share_instances or [])
        }

    @na_utils.trace
    def _build_share_pool_mappings(self, vserver, client,
                                   volume_names_to_instance_ids):
        """Maps share instance IDs to their pool, plus volumes not found."""
        share_pool_mappings = {}
        missing = []
        if not volume_names_to_instance_ids:
            return share_pool_mappings, missing

        volumes = client.get_svm_volumes_with_aggregates(vserver)
        for vol_name, instance_id in volume_names_to_instance_ids.items():
            record = volumes.get(vol_name)
            if not record or not record.get('aggregates'):
                missing.append((vol_name, instance_id))
                continue
            # FlexVol shares occupy a single aggregate.
            share_pool_mappings[instance_id] = record['aggregates'][0]['name']

        return share_pool_mappings, missing

    @na_utils.trace
    def _confirm_auto_failover_flip(
            self, active_svm, promoted_svm, active_cluster_client,
            promoted_cluster_client):
        """Returns the reversed relationship when ONTAP flipped the pair."""
        active_cluster_name = active_cluster_client.get_cluster_name()
        mediators = promoted_cluster_client.get_cluster_mediators(
            peer_cluster_name=active_cluster_name)
        try:
            data_motion.validate_mediator_reachable(
                active_cluster_name, mediators)
        except exception.NetAppException as e:
            # ONTAP cannot complete a reverse resync while the peer
            # cluster is still unreachable.
            LOG.debug('Mediator check against cluster %(cluster)s did '
                      'not pass: %(err)s.',
                      {'cluster': active_cluster_name, 'err': e})
            return None

        svm_info = (promoted_cluster_client.get_vserver_info(promoted_svm)
                    or {})
        subtype = svm_info.get('subtype')
        state = svm_info.get('state')
        if (subtype != na_utils.SVM_SUBTYPE_DEFAULT
                or state != na_utils.SVM_STATE_RUNNING):
            LOG.debug('SVM %(svm)s reports subtype=%(subtype)s, '
                      'state=%(state)s; no unplanned failover.',
                      {'svm': promoted_svm, 'subtype': subtype,
                       'state': state})
            return None

        fields = ('state,healthy,unhealthy_reason,source.path,'
                  'destination.path')
        original_rels = promoted_cluster_client.get_snapmirror_relationships(
            active_svm + ':', promoted_svm + ':', fields=fields)
        if original_rels:
            LOG.debug('SnapMirror relationship from %(src)s to %(dest)s '
                      'is still present; no unplanned failover.',
                      {'src': active_svm, 'dest': promoted_svm})
            return None

        # The promoted SVM is the source of the reversed relationship,
        # so it is only visible from the source endpoint's destination
        # list.
        reversed_rels = promoted_cluster_client.get_snapmirror_relationships(
            promoted_svm + ':', active_svm + ':', fields=fields,
            list_destinations_only=True)
        if not reversed_rels:
            LOG.debug('No reversed SnapMirror relationship from %(src)s '
                      'to %(dest)s; unplanned failover not confirmed.',
                      {'src': promoted_svm, 'dest': active_svm})
            return None

        return reversed_rels[0]

    @na_utils.trace
    def _validate_protected_volumes_match(
            self, src_vserver, src_cluster_client, protected_share_instances):
        """SVM protected share instances check with ONTAP

        Queries Site A for volumes with smas_protection=protected and performs
        a bidirectional comparison against Manila's tracked protected
        instances.
        Raises NetAppException if any divergence is detected.
        """
        expected_names_from_manila_driver = (
            self._map_volume_names_to_instance_ids(protected_share_instances))

        ontap_protected_names = set(
            src_cluster_client.get_smas_protected_volumes(src_vserver))

        manila_driver_but_not_ontap = {
            n: sid for n, sid in expected_names_from_manila_driver.items()
            if n not in ontap_protected_names
        }

        if manila_driver_but_not_ontap:
            msg = _(
                'Protected volume mismatch detected on SVM %(svm)s. '
                'Volumes tracked by Manila driver but not protected in ONTAP: '
                '%(manila_extra)s. '
            ) % {
                'svm': src_vserver,
                'manila_extra': sorted(manila_driver_but_not_ontap.keys())
            }
            raise exception.NetAppException(message=msg)

        return expected_names_from_manila_driver

    @na_utils.trace
    def promote_share_server_replica(self, context, share_server_replica,
                                     share_server_replica_list,
                                     share_server_resources=None,
                                     network_info_list=None):
        """Promote a share server replica to active.

        Performs a failover of SnapMirror relationship by swapping endpoints.
        The promoted replica's SVM becomes the new active
        (source) SVM; the previously active SVM becomes the destination
        (dp_destination).

        :param context: request context.
        :param share_server_replica: the replica to promote to active.
        :param share_server_replica_list: all replicas of the share server.
        :param share_server_resources: dict of resources hosted on the
            replica's share server. Recognized key:
            ``protected_share_instances`` — list of share instances on the
            active share server that are SMAS-protected in ONTAP.
        :param network_info_list: optional list of network info dicts for
            the source share server. Not currently used by this driver.
        :returns: dict with keys ``replica_list`` and
            ``share_pool_mappings``.
        :raises exception.NetAppException
        """
        protected_share_instances = (share_server_resources or {}).get(
            'protected_share_instances', [])
        active_replica = self.find_active_replica(share_server_replica_list)
        if share_server_replica['id'] == active_replica['id']:
            msg = _('Cannot promote share server replica %(id)s as it is '
                    'already the active replica.') % {
                        'id': share_server_replica['id']}
            raise exception.NetAppException(message=msg)

        source_share_server = active_replica['share_server']
        promoted_share_server = share_server_replica['share_server']

        (src_vserver, dest_vserver, src_cluster_client,
         dest_cluster_client) = self._resolve_replica_pair_endpoints(
            source_share_server, promoted_share_server)

        LOG.info('Promoting share server replica %(dest_svm)s to active '
                 '(current active: %(src_svm)s).',
                 {'dest_svm': dest_vserver, 'src_svm': src_vserver})

        # SnapMirror relationship state check.
        relationships = dest_cluster_client.get_snapmirror_relationships(
            src_vserver + ':', dest_vserver + ':',
            fields='uuid,state,healthy,unhealthy_reason')
        if not relationships:
            msg = _('No SVM SnapMirror relationship found between '
                    '%(src)s and %(dest)s.') % {
                        'src': src_vserver, 'dest': dest_vserver}
            raise exception.NetAppException(message=msg)

        rel = relationships[0]
        rel_state = rel.get('state')
        rel_healthy = rel.get('healthy')
        if rel_state != na_utils.SM_IN_SYNC_STATE or not rel_healthy:
            unhealthy_reasons = rel.get('unhealthy_reason') or []
            reason_str = '; '.join(
                '[%(code)s] %(message)s' % r for r in unhealthy_reasons
            ) if unhealthy_reasons else 'unknown reason'
            msg = _('SnapMirror relationship between %(src)s and %(dest)s '
                    'is not ready for failover: state=%(state)s, '
                    'healthy=%(healthy)s (%(reason)s).') % {
                        'src': src_vserver, 'dest': dest_vserver,
                        'state': rel_state, 'healthy': rel_healthy,
                        'reason': reason_str}
            raise exception.NetAppException(message=msg)

        # Mediator connectivity check.
        dest_cluster_name = dest_cluster_client.get_cluster_name()
        mediators = src_cluster_client.get_cluster_mediators(
            peer_cluster_name=dest_cluster_name)
        data_motion.validate_mediator_reachable(dest_cluster_name, mediators)

        # Protected share server instance check
        expected_names_from_manila_driver = (
            self._validate_protected_volumes_match(
                src_vserver, src_cluster_client, protected_share_instances))
        LOG.debug('Pre-check validations completed '
                  '(SnapMirror, mediator, and protected-volume checks).')

        # Trigger failover by swapping SnapMirror endpoints.
        rel_uuid = rel['uuid']
        LOG.debug(
            'Triggering failover: swapping SnapMirror endpoints '
            '(new_src=%(new_src)s, new_dest=%(new_dest)s, rel=%(rel)s).',
            {'new_src': dest_vserver, 'new_dest': src_vserver,
             'rel': rel_uuid})
        dest_cluster_client.failover_svm_snapmirror(
            rel_uuid,
            source_path='%s:' % dest_vserver,
            destination_path='%s:' % src_vserver)
        LOG.info('Failover request completed for '
                 'SnapMirror relationship %(rel)s.', {'rel': rel_uuid})

        # SVM subtype/state verification (secondary check).
        promoted_info = dest_cluster_client.get_vserver_info(dest_vserver)
        old_active_info = src_cluster_client.get_vserver_info(src_vserver)

        promoted_subtype = (promoted_info or {}).get('subtype')
        promoted_state = (promoted_info or {}).get('state')
        if (promoted_subtype != na_utils.SVM_SUBTYPE_DEFAULT
                or promoted_state != na_utils.SVM_STATE_RUNNING):
            msg = _('Promoted SVM %(svm)s is not in the expected state after '
                    'failover: subtype=%(subtype)s, state=%(state)s.') % {
                        'svm': dest_vserver, 'subtype': promoted_subtype,
                        'state': promoted_state}
            raise exception.NetAppException(message=msg)

        old_active_subtype = (old_active_info or {}).get('subtype')
        if old_active_subtype != na_utils.SVM_SUBTYPE_DP_DESTINATION:
            LOG.warning('Demoted SVM %(svm)s subtype is %(subtype)s after '
                        'failover; expected dp_destination. ONTAP may '
                        'still be converging.',
                        {'svm': src_vserver, 'subtype': old_active_subtype})
        LOG.debug('Post-failover SnapMirror and SVM '
                  'state verification completed.')

        # Build return value.
        # Build share_pool_mappings via a single bulk volume GET on Site B.
        # Values are pool (aggregate) names only, keyed by share instance id.
        share_pool_mappings, missing_on_dest_svm = (
            self._build_share_pool_mappings(
                dest_vserver, dest_cluster_client,
                expected_names_from_manila_driver))
        for vol_name, instance_id in missing_on_dest_svm:
            LOG.warning('Volume %(vol)s protected on src SVM was not '
                        'found on dest SVM after failover; host mapping '
                        'skipped for instance %(sid)s.',
                        {'vol': vol_name, 'sid': instance_id})

        # Build replica_list: promoted replica -> active,
        # all others -> out_of_sync.
        replica_list = []
        for replica in share_server_replica_list:
            updated = {'replica_id': replica['id']}
            if replica['id'] == share_server_replica['id']:
                updated['replica_state'] = constants.REPLICA_STATE_ACTIVE
            else:
                updated['replica_state'] = constants.REPLICA_STATE_OUT_OF_SYNC
            replica_list.append(updated)

        LOG.info('Successfully promoted share server replica %(dest)s '
                 'to active (was %(src)s).',
                 {'dest': dest_vserver, 'src': src_vserver})
        return {
            'replica_list': replica_list,
            'share_pool_mappings': share_pool_mappings,
        }

    @na_utils.trace
    def check_for_unplanned_share_server_replica_failover(
            self, context, share_server_replica_list,
            share_server_resources=None):
        """Detects a storage-side failover already performed by ONTAP."""
        no_promote_required = {'promote_required': False}

        protected_share_instances = (share_server_resources or {}).get(
            'protected_share_instances', [])
        active_replica = self.find_active_replica(share_server_replica_list)
        # TODO(kumart): enhance to handle multiple sync/async replica legs.
        inactive_replicas = self._find_nonactive_replicas(
            share_server_replica_list)
        if not active_replica or len(inactive_replicas) != 1:
            return no_promote_required
        inactive_sync_replica = inactive_replicas[0]

        try:
            (active_svm, promoted_svm, active_cluster_client,
             promoted_cluster_client) = (
                self._resolve_replica_pair_endpoints(
                    active_replica['share_server'],
                    inactive_sync_replica['share_server']))

            reversed_rel = self._confirm_auto_failover_flip(
                active_svm, promoted_svm, active_cluster_client,
                promoted_cluster_client)
            if not reversed_rel:
                return no_promote_required

            volume_names_to_instance_ids = (
                self._map_volume_names_to_instance_ids(
                    protected_share_instances))
            share_pool_mappings, missing_on_promoted_svm = (
                self._build_share_pool_mappings(
                    promoted_svm, promoted_cluster_client,
                    volume_names_to_instance_ids))
        except Exception as e:
            LOG.warning('Unplanned failover check did not complete for '
                        'share server replica %(id)s: %(err)s.',
                        {'id': inactive_sync_replica['id'], 'err': e})
            return no_promote_required

        for vol_name, instance_id in missing_on_promoted_svm:
            LOG.warning('Volume %(vol)s was not found on the promoted '
                        'SVM %(svm)s; host mapping skipped for share '
                        'instance %(sid)s.',
                        {'vol': vol_name, 'svm': promoted_svm,
                         'sid': instance_id})

        dm_session = data_motion.DataMotionSession()
        demoted_replica_state = (
            dm_session.map_snapmirror_state_to_replica_status(reversed_rel))

        LOG.info('Detected an unplanned failover of share server replica '
                 '%(id)s: SVM %(new)s is now the SnapMirror source and '
                 'SVM %(old)s the destination (%(state)s).',
                 {'id': inactive_sync_replica['id'], 'new': promoted_svm,
                  'old': active_svm, 'state': demoted_replica_state})
        return {
            'promote_required': True,
            'replica_list': [
                {'replica_id': inactive_sync_replica['id'],
                 'replica_state': constants.REPLICA_STATE_ACTIVE},
                {'replica_id': active_replica['id'],
                 'replica_state': demoted_replica_state},
            ],
            'share_pool_mappings': share_pool_mappings,
        }
