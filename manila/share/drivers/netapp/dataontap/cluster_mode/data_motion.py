# Copyright (c) 2016 Alex Meade.  All rights reserved.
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
NetApp Data ONTAP data motion library.

This library handles transferring data from a source to a destination. Its
responsibility is to handle this as efficiently as possible given the
location of the data's source and destination. This includes cloning,
SnapMirror, and copy-offload as improvements to brute force data transfer.
"""

import re

from oslo_config import cfg
from oslo_log import log
from oslo_utils import excutils

from manila.common import constants
from manila import exception
from manila.i18n import _
from manila.share import configuration
from manila.share import driver
from manila.share.drivers.netapp.dataontap.client import api as netapp_api
from manila.share.drivers.netapp.dataontap.client import client_cmode
from manila.share.drivers.netapp.dataontap.client import client_cmode_rest
from manila.share.drivers.netapp import options as na_opts
from manila.share.drivers.netapp import utils as na_utils
from manila.share import utils as share_utils
from manila import utils


LOG = log.getLogger(__name__)
CONF = cfg.CONF


def get_backend_configuration(backend_name):
    config_stanzas = CONF.list_all_sections()
    if backend_name not in config_stanzas:
        msg = _("Could not find backend stanza %(backend_name)s in "
                "configuration which is required for replication or migration "
                "workflows with the source backend. Available stanzas are "
                "%(stanzas)s")
        params = {
            "stanzas": config_stanzas,
            "backend_name": backend_name,
        }
        raise exception.BadConfigurationException(reason=msg % params)

    config = configuration.Configuration(driver.share_opts,
                                         config_group=backend_name)
    if config.driver_handles_share_servers:
        # NOTE(dviroel): avoid using a pre-create vserver on DHSS == True mode
        # when retrieving remote backend configuration.
        config.netapp_vserver = None
    config.append_config_values(na_opts.netapp_cluster_opts)
    config.append_config_values(na_opts.netapp_connection_opts)
    config.append_config_values(na_opts.netapp_basicauth_opts)
    config.append_config_values(na_opts.netapp_certificateauth_opts)
    config.append_config_values(na_opts.netapp_transport_opts)
    config.append_config_values(na_opts.netapp_support_opts)
    config.append_config_values(na_opts.netapp_provisioning_opts)
    config.append_config_values(na_opts.netapp_data_motion_opts)
    config.append_config_values(na_opts.netapp_proxy_opts)
    config.append_config_values(na_opts.netapp_backup_opts)

    return config


def get_backup_configuration(backup_type):
    config_stanzas = CONF.list_all_sections()
    if backup_type not in config_stanzas:
        msg = _("Could not find backup_type stanza %(backup_type)s in "
                "configuration which is required for backup workflows "
                "with the source share. Available stanzas are "
                "%(stanzas)s")
        params = {
            "stanzas": config_stanzas,
            "backup_type": backup_type,
        }
        raise exception.BadConfigurationException(reason=msg % params)
    config = configuration.Configuration(driver.share_opts,
                                         config_group=backup_type)
    config.append_config_values(na_opts.netapp_backup_opts)
    return config


def get_client_for_backend(backend_name, vserver_name=None,
                           force_rest_client=False):
    config = get_backend_configuration(backend_name)
    if config.netapp_use_legacy_client and not force_rest_client:
        client = client_cmode.NetAppCmodeClient(
            transport_type=config.netapp_transport_type,
            ssl_cert_path=config.netapp_ssl_cert_path,
            username=config.netapp_login,
            password=config.netapp_password,
            hostname=config.netapp_server_hostname,
            port=config.netapp_server_port,
            vserver=vserver_name or config.netapp_vserver,
            trace=na_utils.TRACE_API,
            private_key_file=config.netapp_private_key_file,
            certificate_file=config.netapp_certificate_file,
            ca_certificate_file=config.netapp_ca_certificate_file,
            certificate_host_validation=(
                config.netapp_certificate_host_validation))
    else:
        client = client_cmode_rest.NetAppRestClient(
            transport_type=config.netapp_transport_type,
            ssl_cert_path=config.netapp_ssl_cert_path,
            username=config.netapp_login,
            password=config.netapp_password,
            hostname=config.netapp_server_hostname,
            port=config.netapp_server_port,
            vserver=vserver_name or config.netapp_vserver,
            async_rest_timeout=config.netapp_rest_operation_timeout,
            trace=na_utils.TRACE_API,
            private_key_file=config.netapp_private_key_file,
            certificate_file=config.netapp_certificate_file,
            ca_certificate_file=config.netapp_ca_certificate_file,
            certificate_host_validation=(
                config.netapp_certificate_host_validation))

    return client


def get_client_for_host(host):
    """Returns a cluster client to the desired host."""
    backend_name = share_utils.extract_host(host, level='backend_name')
    client = get_client_for_backend(backend_name)
    return client


@na_utils.trace
def validate_mediator_reachable(peer_cluster_name, mediators):
    """Validate that a mediator is reachable and connected.

    :param peer_cluster_name: name of the peer cluster (for error messages).
    :param mediators: list of mediator records from get_cluster_mediators().
    """
    if not mediators:
        msg = _("No mediator configured for cluster pair with "
                "'%(peer)s'. Configure a mediator on both clusters "
                "before retrying.")
        raise exception.NetAppException(
            msg % {'peer': peer_cluster_name})
    mediator = mediators[0]
    if not mediator.get('reachable'):
        msg = _("Mediator for cluster pair with '%(peer)s' is not "
                "reachable.")
        raise exception.NetAppException(
            msg % {'peer': peer_cluster_name})
    if mediator.get('peer_mediator_connectivity') != 'connected':
        msg = _("Peer mediator connectivity for '%(peer)s' is "
                "'%(state)s', expected 'connected'.")
        raise exception.NetAppException(
            msg % {'peer': peer_cluster_name,
                   'state': mediator.get(
                       'peer_mediator_connectivity', 'unknown')})


class DataMotionSession(object):

    def _get_backend_volume_name(self, config, share_obj):
        """Return the calculated backend name of the share.

        Uses the netapp_volume_name_template configuration value for the
        backend to calculate the volume name on the array for the share.
        """
        volume_name = config.netapp_volume_name_template % {
            'share_id': share_obj['id'].replace('-', '_')}
        return volume_name

    def _get_backend_qos_policy_group_name(self, share):
        """Get QoS policy name according to QoS policy group name template."""
        __, config = self.get_backend_name_and_config_obj(share['host'])
        return config.netapp_qos_policy_group_name_template % {
            'share_id': share['id'].replace('-', '_')}

    def _get_backend_snapmirror_policy_name_svm(self, share_server_id,
                                                backend_name):
        config = get_backend_configuration(backend_name)
        return (config.netapp_snapmirror_policy_name_svm_template
                % {'share_server_id': share_server_id.replace('-', '_')})

    def get_vserver_from_share_server(self, share_server):
        backend_details = share_server.get('backend_details')
        if backend_details:
            return backend_details.get('vserver_name')

    def get_vserver_from_share(self, share_obj):
        share_server = share_obj.get('share_server')
        if share_server:
            return self.get_vserver_from_share_server(share_server)

    def get_backend_name_and_config_obj(self, host):
        backend_name = share_utils.extract_host(host, level='backend_name')
        config = get_backend_configuration(backend_name)
        return backend_name, config

    def get_backend_info_for_share(self, share_obj):
        backend_name, config = self.get_backend_name_and_config_obj(
            share_obj['host'])
        vserver = (self.get_vserver_from_share(share_obj) or
                   config.netapp_vserver)
        volume_name = self._get_backend_volume_name(config, share_obj)

        return volume_name, vserver, backend_name

    @na_utils.trace
    def get_policy_from_share_replica_metadata(self, share_replica):
        """Extracts replication policy from share replica metadata."""
        metadata = share_replica.get('metadata', {})
        LOG.debug("share_replica metadata is %s", metadata)
        replication_policy = (metadata.get('replication_policy',
                              na_utils.MIRROR_ALL_SNAP_POLICY))
        # Determine if the policy is synchronous. We need to change
        # to call ONTAP when we support custom policies.
        is_sync_policy = replication_policy in na_utils.SUPPORTED_SYNC_POLICIES
        LOG.debug("is_sync_policy: %s", is_sync_policy)
        return replication_policy, is_sync_policy

    def get_client_and_vserver_name(self, share_server):
        destination_host = share_server.get('host')
        vserver = self.get_vserver_from_share_server(share_server)
        backend, __ = self.get_backend_name_and_config_obj(destination_host)
        client = get_client_for_backend(backend, vserver_name=vserver)

        return client, vserver

    def get_snapmirrors(self, source_share_obj, dest_share_obj):
        dest_volume_name, dest_vserver, dest_backend = (
            self.get_backend_info_for_share(dest_share_obj))
        dest_client = get_client_for_backend(dest_backend,
                                             vserver_name=dest_vserver)

        src_volume_name, src_vserver, __ = self.get_backend_info_for_share(
            source_share_obj)

        snapmirrors = dest_client.get_snapmirrors(
            source_vserver=src_vserver, dest_vserver=dest_vserver,
            source_volume=src_volume_name, dest_volume=dest_volume_name,
            desired_attributes=['relationship-status',
                                'policy',
                                'policy-type',
                                'mirror-state',
                                'schedule',
                                'source-vserver',
                                'source-volume',
                                'last-transfer-end-timestamp',
                                'last-transfer-size',
                                'last-transfer-error'])
        return snapmirrors

    @na_utils.trace
    def create_snapmirror(self, source_share_obj, dest_share_obj,
                          relationship_type, mount=False):
        """Sets up a SnapMirror relationship between two volumes.

        1. Create SnapMirror relationship.
        2. Initialize data transfer asynchronously.
        3. Mount destination volume if requested.
        """
        dest_volume_name, dest_vserver, dest_backend = (
            self.get_backend_info_for_share(dest_share_obj))
        dest_client = get_client_for_backend(dest_backend,
                                             vserver_name=dest_vserver)

        src_volume_name, src_vserver, __ = self.get_backend_info_for_share(
            source_share_obj)

        policy, is_sync_policy = (
            self.get_policy_from_share_replica_metadata(dest_share_obj))

        # 1. Create SnapMirror relationship
        config = get_backend_configuration(dest_backend)
        if is_sync_policy:
            """skip the schedule setting incase of sync policy type
            as per NetApp design"""
            schedule = None
        else:
            schedule = config.netapp_snapmirror_schedule

        dest_client.create_snapmirror_vol(src_vserver,
                                          src_volume_name,
                                          dest_vserver,
                                          dest_volume_name,
                                          relationship_type,
                                          schedule=schedule,
                                          policy=policy)

        # 2. Initialize snapmirror transfer of the initial data
        state = (
            na_utils.SM_IN_SYNC_STATE
            if is_sync_policy
            else na_utils.SM_SNAPMIRRORED_STATE
        )
        dest_client.initialize_snapmirror_vol(src_vserver,
                                              src_volume_name,
                                              dest_vserver,
                                              dest_volume_name,
                                              state=state)

        # 3. Mount the destination volume and create a junction path
        if mount:
            replica_config = get_backend_configuration(dest_backend)
            self.wait_for_mount_replica(
                dest_client, dest_volume_name,
                timeout=replica_config.netapp_mount_replica_timeout,
                mount_point_name=dest_share_obj.get('mount_point_name'))

    def delete_snapmirror(self, source_share_obj, dest_share_obj,
                          release=True, relationship_info_only=False):
        """Ensures all information about a SnapMirror relationship is removed.

        For synchronous (Sync/StrictSync) policies the teardown order is
        critical to avoid a permanent deadlock that orphans the DP volume:

        - abort_snapmirror_vol MUST NOT be called for sync policies: it
          destroys the common base snapshot, causing snapmirror-destroy-iter
          to silently no-op and leaving the relationship in a state where
          quiesce/break/resync/delete all refuse each other.
        - The release on the source MUST happen after the dest relationship
          is deleted (not before), and only once the source entry has
          transitioned to OutOfSync (~2 min); releasing while InSync triggers
          auto-resync churn that blocks quiesce indefinitely.

        Sync policy sequence:
        1. Quiesce dest (no abort)
        2. Delete dest relationship
        3. Wait for source entry to reach OutOfSync (~2 min)
        4. Release source

        Async policy sequence (unchanged):
        1. Abort any ongoing transfers
        2. Quiesce dest
        3. Delete dest relationship
        4. Release source
        """
        dest_volume_name, dest_vserver, dest_backend = (
            self.get_backend_info_for_share(dest_share_obj))
        dest_client = get_client_for_backend(dest_backend,
                                             vserver_name=dest_vserver)
        dest_config = get_backend_configuration(dest_backend)

        src_volume_name, src_vserver, src_backend = (
            self.get_backend_info_for_share(source_share_obj))

        # Detect sync policy from replica metadata.
        policy, is_sync_policy = self.get_policy_from_share_replica_metadata(
            dest_share_obj)

        if is_sync_policy:
            # Sync path: quiesce (no abort), wait quiesced, delete, wait
            # source OutOfSync, then release. See docstring for the full
            # rationale.
            try:
                dest_client.quiesce_snapmirror_vol(src_vserver,
                                                   src_volume_name,
                                                   dest_vserver,
                                                   dest_volume_name)
            except netapp_api.NaApiError as e:
                with excutils.save_and_reraise_exception() as exc_context:
                    if (e.code == netapp_api.EOBJECTNOTFOUND or
                            e.code == netapp_api.ESOURCE_IS_DIFFERENT or
                            "(entry doesn't exist)" in e.message):
                        LOG.info('No snapmirror relationship to quiesce for '
                                 'volume %s.', dest_volume_name)
                        exc_context.reraise = False
            else:
                self.wait_for_snapmirror_quiesced(
                    dest_client, src_vserver, src_volume_name, dest_vserver,
                    dest_volume_name,
                    timeout=dest_config.netapp_snapmirror_quiesce_timeout)

            try:
                dest_client.delete_snapmirror_vol(src_vserver,
                                                  src_volume_name,
                                                  dest_vserver,
                                                  dest_volume_name)
            except netapp_api.NaApiError as e:
                with excutils.save_and_reraise_exception() as exc_context:
                    if (e.code == netapp_api.EOBJECTNOTFOUND or
                            e.code == netapp_api.ESOURCE_IS_DIFFERENT or
                            "(entry doesn't exist)" in e.message):
                        LOG.info('No snapmirror relationship to delete')
                        exc_context.reraise = False
            else:
                self.wait_for_snapmirror_delete(
                    dest_client, src_vserver, src_volume_name,
                    dest_vserver, dest_volume_name,
                    timeout=dest_config.netapp_snapmirror_release_timeout)

            if release:
                try:
                    src_client = get_client_for_backend(
                        src_backend, vserver_name=src_vserver)
                except Exception:
                    LOG.warning('Skipping SnapMirror release for source '
                                'volume %(volume)s: failed to get a client '
                                'for backend %(backend)s.',
                                {'volume': src_volume_name,
                                 'backend': src_backend}, exc_info=True)
                    src_client = None

                if src_client:
                    src_config = get_backend_configuration(src_backend)
                    release_timeout = (
                        src_config.netapp_snapmirror_release_timeout)
                    self.wait_for_snapmirror_out_of_sync_then_release(
                        src_vserver, dest_vserver, src_volume_name,
                        dest_volume_name, relationship_info_only, src_client,
                        timeout=release_timeout)
        else:
            # Async path: original sequence.
            # 1. Abort any ongoing transfers
            try:
                dest_client.abort_snapmirror_vol(src_vserver,
                                                 src_volume_name,
                                                 dest_vserver,
                                                 dest_volume_name,
                                                 clear_checkpoint=False)
            except netapp_api.NaApiError:
                # Snapmirror is already deleted
                pass

            # 2. Quiesce the snapmirror relationship
            try:
                dest_client.quiesce_snapmirror_vol(src_vserver,
                                                   src_volume_name,
                                                   dest_vserver,
                                                   dest_volume_name)
            except netapp_api.NaApiError:
                # Snapmirror is already deleted
                pass

            # 3. Delete SnapMirror Relationship and cleanup dest snapshots
            try:
                dest_client.delete_snapmirror_vol(src_vserver,
                                                  src_volume_name,
                                                  dest_vserver,
                                                  dest_volume_name)
            except netapp_api.NaApiError as e:
                with excutils.save_and_reraise_exception() as exc_context:
                    if (e.code == netapp_api.EOBJECTNOTFOUND or
                            e.code == netapp_api.ESOURCE_IS_DIFFERENT or
                            "(entry doesn't exist)" in e.message):
                        LOG.info('No snapmirror relationship to delete')
                        exc_context.reraise = False
            else:
                self.wait_for_snapmirror_delete(
                    dest_client, src_vserver, src_volume_name,
                    dest_vserver, dest_volume_name,
                    timeout=dest_config.netapp_snapmirror_release_timeout)

            if release:
                try:
                    src_client = get_client_for_backend(
                        src_backend, vserver_name=src_vserver)
                except Exception:
                    LOG.warning('Skipping SnapMirror release for source '
                                'volume %(volume)s: failed to get a client '
                                'for backend %(backend)s.',
                                {'volume': src_volume_name,
                                 'backend': src_backend}, exc_info=True)
                    src_client = None

                # 4. Cleanup SnapMirror relationship on source
                if src_client:
                    src_config = get_backend_configuration(src_backend)
                    release_timeout = (
                        src_config.netapp_snapmirror_release_timeout)
                    self.wait_for_snapmirror_release_vol(
                        src_vserver, dest_vserver, src_volume_name,
                        dest_volume_name, relationship_info_only, src_client,
                        timeout=release_timeout)

    def update_snapmirror(self, source_share_obj, dest_share_obj):
        """Schedule a snapmirror update to happen on the backend."""
        dest_volume_name, dest_vserver, dest_backend = (
            self.get_backend_info_for_share(dest_share_obj))
        dest_client = get_client_for_backend(dest_backend,
                                             vserver_name=dest_vserver)

        src_volume_name, src_vserver, __ = self.get_backend_info_for_share(
            source_share_obj)

        # Update SnapMirror
        dest_client.update_snapmirror_vol(src_vserver,
                                          src_volume_name,
                                          dest_vserver,
                                          dest_volume_name)

    def quiesce_then_abort_svm(self, source_share_server, dest_share_server):
        source_client, source_vserver = self.get_client_and_vserver_name(
            source_share_server)
        dest_client, dest_vserver = self.get_client_and_vserver_name(
            dest_share_server)

        # 1. Attempt to quiesce, then abort
        dest_client.quiesce_snapmirror_svm(source_vserver, dest_vserver)

        dest_backend = share_utils.extract_host(dest_share_server['host'],
                                                level='backend_name')
        config = get_backend_configuration(dest_backend)
        retries = config.netapp_snapmirror_quiesce_timeout / 5

        @utils.retry(retry_param=exception.ReplicationException,
                     interval=5,
                     retries=retries,
                     backoff_rate=1)
        def wait_for_quiesced():
            snapmirror = dest_client.get_snapmirrors_svm(
                source_vserver=source_vserver, dest_vserver=dest_vserver,
                desired_attributes=['relationship-status', 'mirror-state']
            )[0]
            if snapmirror.get('relationship-status') not in ['quiesced',
                                                             'paused']:
                raise exception.ReplicationException(
                    reason="Snapmirror relationship is not quiesced.")

        try:
            wait_for_quiesced()
        except exception.ReplicationException:
            dest_client.abort_snapmirror_svm(source_vserver,
                                             dest_vserver,
                                             clear_checkpoint=False)

    def quiesce_then_abort(self, source_share_obj, dest_share_obj,
                           quiesce_wait_time=None):
        dest_volume, dest_vserver, dest_backend = (
            self.get_backend_info_for_share(dest_share_obj))
        dest_client = get_client_for_backend(dest_backend,
                                             vserver_name=dest_vserver)

        src_volume, src_vserver, __ = self.get_backend_info_for_share(
            source_share_obj)

        # 1. Attempt to quiesce, then abort
        dest_client.quiesce_snapmirror_vol(src_vserver,
                                           src_volume,
                                           dest_vserver,
                                           dest_volume)

        config = get_backend_configuration(dest_backend)
        timeout = (
            quiesce_wait_time or config.netapp_snapmirror_quiesce_timeout)
        retries = int(timeout / 5) or 1

        @utils.retry(retry_param=exception.ReplicationException,
                     interval=5,
                     retries=retries,
                     backoff_rate=1)
        def wait_for_quiesced():
            snapmirror = dest_client.get_snapmirrors(
                source_vserver=src_vserver, dest_vserver=dest_vserver,
                source_volume=src_volume, dest_volume=dest_volume,
                desired_attributes=['relationship-status', 'mirror-state']
            )[0]
            if snapmirror.get('relationship-status') not in ['quiesced',
                                                             'paused']:
                raise exception.ReplicationException(
                    reason="Snapmirror relationship is not quiesced.")

        try:
            wait_for_quiesced()
        except exception.ReplicationException:
            msg_args = {
                'timeout': config.netapp_snapmirror_quiesce_timeout,
                'src_volume': src_volume,
                'dest_volume': dest_volume,
            }
            msg = (
                'failed to quiesce snapmirror in %(timeout)s seconds: '
                'abort snapmirror from %(src_volume)s to %(dest_volume)s'
            ) % msg_args
            LOG.warning(msg)
            dest_client.abort_snapmirror_vol(src_vserver,
                                             src_volume,
                                             dest_vserver,
                                             dest_volume,
                                             clear_checkpoint=False)

    def break_snapmirror(self, source_share_obj, dest_share_obj, mount=True,
                         quiesce_wait_time=None):
        """Breaks SnapMirror relationship.

        1. Quiesce any ongoing snapmirror transfers
        2. Wait until snapmirror finishes transfers and enters quiesced state
        3. Break snapmirror
        4. Wait for volume to transition from DP to RW
        5. Mount the destination volume so it is exported as a share
        """
        dest_volume_name, dest_vserver, dest_backend = (
            self.get_backend_info_for_share(dest_share_obj))
        dest_client = get_client_for_backend(dest_backend,
                                             vserver_name=dest_vserver)

        src_volume_name, src_vserver, __ = self.get_backend_info_for_share(
            source_share_obj)

        # 1. Attempt to quiesce, then abort
        self.quiesce_then_abort(source_share_obj, dest_share_obj,
                                quiesce_wait_time=quiesce_wait_time)

        # 2. Break SnapMirror
        config = get_backend_configuration(dest_backend)
        abort_retries = config.netapp_snapmirror_abort_timeout / 5

        @utils.retry(retry_param=exception.ReplicationException,
                     interval=5,
                     retries=int(abort_retries),
                     backoff_rate=1)
        def wait_for_aborted():
            try:
                dest_client.break_snapmirror_vol(src_vserver,
                                                 src_volume_name,
                                                 dest_vserver,
                                                 dest_volume_name)
            except netapp_api.NaApiError as e:
                undergoing_abort = 'Abort in progress'
                if (e.code == netapp_api.EAPIERROR and
                        undergoing_abort in e.message):
                    raise exception.ReplicationException(
                        reason="Snapmirror relationship is aborting.")
                else:
                    raise

        try:
            wait_for_aborted()
        except exception.ReplicationException:
            msg_args = {
                'timeout': config.netapp_snapmirror_abort_timeout,
                'src_volume': src_volume_name,
                'dest_volume': dest_volume_name,
            }
            msg = (
                'failed waiting for abort snapmirror in %(timeout)s seconds: '
                'break snapmirror from %(src_volume)s to %(dest_volume)s'
            ) % msg_args
            raise exception.ReplicationException(reason=msg)

        # 3. Wait for volume to become RW after break
        config = get_backend_configuration(dest_backend)
        timeout = config.netapp_snapmirror_quiesce_timeout
        retries = int(timeout / 5) or 1

        @utils.retry(retry_param=exception.ReplicationException,
                     interval=5,
                     retries=retries,
                     backoff_rate=1)
        def wait_for_rw_volume():
            volume = dest_client.get_volume(dest_volume_name)
            volume_type = volume.get('type')
            if volume_type != 'rw':
                msg_args = {
                    'volume': dest_volume_name,
                    'type': volume_type,
                }
                msg = ('Volume %(volume)s is still type %(type)s, '
                       'waiting for RW after snapmirror break.') % msg_args
                LOG.debug(msg)
                raise exception.ReplicationException(reason=msg)

        try:
            wait_for_rw_volume()
        except exception.ReplicationException:
            msg_args = {
                'volume': dest_volume_name,
                'timeout': timeout,
            }
            msg = _('Volume %(volume)s did not become RW within %(timeout)s '
                    'seconds after snapmirror break.') % msg_args
            LOG.exception(msg)
            raise exception.NetAppException(message=msg)

        # 4. Mount the destination volume and create a junction path
        if mount:
            dest_client.mount_volume(dest_volume_name)

    def resync_snapmirror(self, source_share_obj, dest_share_obj):
        """Resync SnapMirror relationship. """
        dest_volume_name, dest_vserver, dest_backend = (
            self.get_backend_info_for_share(dest_share_obj))
        dest_client = get_client_for_backend(dest_backend,
                                             vserver_name=dest_vserver)

        src_volume_name, src_vserver, __ = self.get_backend_info_for_share(
            source_share_obj)

        dest_client.resync_snapmirror_vol(src_vserver,
                                          src_volume_name,
                                          dest_vserver,
                                          dest_volume_name)

    def modify_snapmirror(self, source_share_obj, dest_share_obj,
                          schedule=None):
        """Modify SnapMirror relationship: set schedule"""
        dest_volume_name, dest_vserver, dest_backend = (
            self.get_backend_info_for_share(dest_share_obj))
        dest_client = get_client_for_backend(dest_backend,
                                             vserver_name=dest_vserver)

        src_volume_name, src_vserver, __ = self.get_backend_info_for_share(
            source_share_obj)

        if schedule is None:
            config = get_backend_configuration(dest_backend)
            schedule = config.netapp_snapmirror_schedule

        dest_client.modify_snapmirror_vol(src_vserver,
                                          src_volume_name,
                                          dest_vserver,
                                          dest_volume_name,
                                          schedule=schedule)

    def resume_snapmirror(self, source_share_obj, dest_share_obj):
        """Resume SnapMirror relationship from a quiesced state."""
        dest_volume_name, dest_vserver, dest_backend = (
            self.get_backend_info_for_share(dest_share_obj))
        dest_client = get_client_for_backend(dest_backend,
                                             vserver_name=dest_vserver)

        src_volume_name, src_vserver, __ = self.get_backend_info_for_share(
            source_share_obj)

        dest_client.resume_snapmirror_vol(src_vserver,
                                          src_volume_name,
                                          dest_vserver,
                                          dest_volume_name)

    @na_utils.trace
    def change_snapmirror_source(self, replica,
                                 orig_source_replica,
                                 new_source_replica, replica_list,
                                 is_flexgroup=False):
        """Creates SnapMirror relationship from the new source to destination.

        1. Delete all snapmirrors involving the replica, but maintain
        snapmirror metadata and snapshots for efficiency
        2. For DHSS=True scenarios, creates a new vserver peer relationship if
        it does not exists
        3. Ensure a new source -> replica snapmirror exists
        4. Resync new source -> replica snapmirror relationship
        """

        replica_volume_name, replica_vserver, replica_backend = (
            self.get_backend_info_for_share(replica))
        replica_client = get_client_for_backend(replica_backend,
                                                vserver_name=replica_vserver)

        new_src_volume_name, new_src_vserver, new_src_backend = (
            self.get_backend_info_for_share(new_source_replica))

        if replica['id'] == orig_source_replica['id']:
            # Take the policy from the existing snapmirror relationship
            # if the replica is the original active replica. This is to ensure
            # the same policy is used when the replica is resynced with the
            # new source.
            try:
                snapmirrors = self.get_snapmirrors(
                    orig_source_replica, new_source_replica)
                policy = (snapmirrors[0].get("policy")
                          if snapmirrors and len(snapmirrors) > 0
                          else None)
                is_sync_policy = policy in na_utils.SUPPORTED_SYNC_POLICIES
            except netapp_api.NaApiError:
                LOG.exception("Could not get snapmirrors for replica %s.",
                              replica['id'])
                msg = (_('Could not get snapmirrors for replica %s.')
                       % replica['id'])
                raise exception.NetAppException(message=msg)
        else:
            """If the replica is not the original active replica then
            get the policy from the replica's metadata."""
            policy, is_sync_policy = (
                self.get_policy_from_share_replica_metadata(replica))

        # 1. delete
        for other_replica in replica_list:
            if other_replica['id'] == replica['id']:
                continue

            # deletes all snapmirror relationships involving this replica to
            # ensure new relation can be set. For efficient snapmirror, it
            # does not remove the snapshots, always releasing the relationship.
            self.delete_snapmirror(other_replica, replica,
                                   release=True,
                                   relationship_info_only=True)
            self.delete_snapmirror(replica, other_replica,
                                   release=True,
                                   relationship_info_only=True)

        # 2. vserver operations when driver handles share servers
        replica_config = get_backend_configuration(replica_backend)
        if (replica_config.driver_handles_share_servers
                and replica_vserver != new_src_vserver):
            # create vserver peering if does not exists
            if not replica_client.get_vserver_peers(replica_vserver,
                                                    new_src_vserver):
                new_src_client = get_client_for_backend(
                    new_src_backend, vserver_name=new_src_vserver)
                # Cluster name is needed for setting up the vserver peering
                new_src_cluster_name = new_src_client.get_cluster_name()
                replica_cluster_name = replica_client.get_cluster_name()

                replica_client.create_vserver_peer(
                    replica_vserver, new_src_vserver,
                    peer_cluster_name=new_src_cluster_name)
                if new_src_cluster_name != replica_cluster_name:
                    new_src_client.accept_vserver_peer(new_src_vserver,
                                                       replica_vserver)

        # 3. create
        if is_sync_policy:
            """skip the schedule setting incase of sync policy type
            as per NetApp design"""
            schedule = None
        else:
            schedule = replica_config.netapp_snapmirror_schedule
        relationship_type = na_utils.EXTENDED_DATA_PROTECTION_TYPE
        replica_client.create_snapmirror_vol(new_src_vserver,
                                             new_src_volume_name,
                                             replica_vserver,
                                             replica_volume_name,
                                             relationship_type,
                                             schedule=schedule,
                                             policy=policy)

        # 4. resync
        replica_client.resync_snapmirror_vol(new_src_vserver,
                                             new_src_volume_name,
                                             replica_vserver,
                                             replica_volume_name)

        return is_sync_policy

    @na_utils.trace
    def remove_qos_on_old_active_replica(self, orig_active_replica,
                                         qos_type_specs):

        replica_volume_name, replica_vserver, replica_backend = (
            self.get_backend_info_for_share(orig_active_replica))
        replica_client = get_client_for_backend(
            replica_backend, vserver_name=replica_vserver)

        if qos_type_specs:
            try:
                if qos_type_specs.get('policy_type') == 'fixed':
                    replica_client.set_qos_policy_group_for_volume(
                        replica_volume_name, 'none')
                else:
                    replica_client.set_qos_adaptive_policy_group_for_volume(
                        replica_volume_name, 'none')
            except exception.StorageCommunicationException:
                LOG.exception("Could not communicate with the backend "
                              "for replica %s to unset QoS policy and mark "
                              "the QoS policy group for deletion.",
                              orig_active_replica['id'])
        else:
            try:
                old_active_replica_qos_policy = (
                    self._get_backend_qos_policy_group_name(
                        orig_active_replica))
                replica_client.set_qos_policy_group_for_volume(
                    replica_volume_name, 'none')
                replica_client.mark_qos_policy_group_for_deletion(
                    old_active_replica_qos_policy)
            except exception.StorageCommunicationException:
                LOG.exception("Could not communicate with the backend "
                              "for replica %s to unset QoS policy and mark "
                              "the QoS policy group for deletion.",
                              orig_active_replica['id'])

    def create_snapmirror_svm(self, source_share_server,
                              dest_share_server):
        """Sets up a SnapMirror relationship between two vServers.

        1. Create a SnapMirror policy for SVM DR
        2. Create SnapMirror relationship
        3. Initialize data transfer asynchronously
        """
        dest_client, dest_vserver = self.get_client_and_vserver_name(
            dest_share_server)
        src_vserver = self.get_vserver_from_share_server(source_share_server)

        # 1: Create SnapMirror policy for SVM DR
        dest_backend_name = share_utils.extract_host(dest_share_server['host'],
                                                     level='backend_name')
        policy_name = self._get_backend_snapmirror_policy_name_svm(
            dest_share_server['id'],
            dest_backend_name,
        )
        dest_client.create_snapmirror_policy(policy_name)

        # 2. Create SnapMirror relationship
        dest_client.create_snapmirror_svm(src_vserver,
                                          dest_vserver,
                                          policy=policy_name,
                                          schedule='hourly')

        # 2. Initialize async transfer of the initial data
        dest_client.initialize_snapmirror_svm(src_vserver,
                                              dest_vserver)

    def create_share_server_replica(self, source_share_server,
                                    replica_share_server, replication_type,
                                    replication_policy=None,
                                    destination_ipspace=None):
        """Creates a share server replica relationship at share server level.

        :param source_share_server: active source share server.
        :param replica_share_server: new replica share server; its
            host identifies the peer backend and its id names the dp-dest SVM.
        :param replication_type: 'sync' for SM-as NAS;
        :param replication_policy: SnapMirror policy name.
        :param destination_ipspace: optional IPspace name for the
            auto-created dp-destination SVM on a custom-IPSpace network.

        :return: dict with the relationship uuid, the post-init replica
            status ('in_sync'/'out_of_sync'), and backend_details containing
            vserver_name (dp-dest SVM) and, for AutomatedFailOver policy only,
            ports propagated from the source share server's backend_details.
        """
        init_state = self._get_svm_relationship_init_state(replication_type)

        # NOTE: The SM-as NAS flow (version gate, cluster peering and mediator
        # checks, and the SnapMirror relationship create/get calls below) is
        # only implemented on the REST client. Force REST clients here so the
        # flow works on backends still configured with netapp_use_legacy_client
        # (ZAPI), mirroring share_server_migrate / lib_multi_svm.
        src_backend, __ = self.get_backend_name_and_config_obj(
            source_share_server.get('host'))
        src_vserver = self.get_vserver_from_share_server(source_share_server)
        src_client = get_client_for_backend(
            src_backend, vserver_name=src_vserver, force_rest_client=True)

        dest_backend = share_utils.extract_host(
            replica_share_server['host'], level='backend_name')
        dest_config = get_backend_configuration(dest_backend)
        dest_client = get_client_for_backend(
            dest_backend, force_rest_client=True)

        dp_dest_svm_name = (dest_config.netapp_vserver_name_template
                            % replica_share_server['id'])
        src_path = src_vserver + ':'
        dest_path = dp_dest_svm_name + ':'
        source_cluster_name = src_client.get_cluster_name()
        destination_cluster_name = dest_client.get_cluster_name()

        # Step 1: dual-cluster version gate + peering + mediator pre-checks.
        self._validate_smas_prerequisites(
            src_client, dest_client, source_cluster_name,
            destination_cluster_name)

        # NOTE: Neither bundled create_snapmirror_relationship mode works for
        # tenant SVMs in a dedicated (non-Default) IPspace:
        #  - create_destination=True runs ONTAP's own SVM-peering, which
        #    requires the SVM IPspace to match the cluster-peer IPspace and
        #    fails.
        #  - create_destination=False peers cleanly (we do it explicitly,
        #    which works across IPspaces) but ONTAP no longer auto-protects the
        #    source volumes.
        # So: pre-create the dp-dest SVM, peer explicitly, create the
        # relationship with create_destination=False, then explicitly mark the
        # source data volumes smas_protection=protected before initialize.
        svm_created = False
        peer_created = False
        relationship_uuid = None
        try:
            # Step 2: pre-create the dp-destination SVM (also assigns
            # aggregates) in the replica network's IPspace (resolved by
            # _setup_share_server_replica_dest_network).
            aggregate_names = self._get_matching_aggregates(
                dest_client, dest_config)
            dest_client.create_vserver_dp_destination(
                dp_dest_svm_name, aggregate_names, destination_ipspace,
                dest_config.netapp_delete_retention_hours)
            svm_created = True
            dest_client.disable_vserver_web_services(dp_dest_svm_name)

            # Step 3: explicitly peer the SVMs (skip if already peered).
            existing_peers = dest_client.get_vserver_peers(
                dp_dest_svm_name, src_vserver)
            if not existing_peers:
                dest_client.create_vserver_peer(
                    dp_dest_svm_name, src_vserver,
                    peer_cluster_name=source_cluster_name)
                src_client.accept_vserver_peer(src_vserver, dp_dest_svm_name)
                peer_created = True

            # Step 4: create the relationship against the pre-created,
            # pre-peered destination SVM. create_destination=False: ONTAP's
            # bundled peering would re-fail the IPspace check, so we peered
            # explicitly above.
            dest_client.create_snapmirror_relationship(
                src_path, dest_path,
                source_cluster_name=source_cluster_name,
                destination_cluster_name=destination_cluster_name,
                policy_name=replication_policy,
                create_destination=False)

            relationships = dest_client.get_snapmirror_relationships(
                src_path, dest_path, fields='uuid')
            relationship_uuid = relationships[0]['uuid']

            # Step 5: mark the source SVM's data volumes protected. With
            # create_destination=False ONTAP does not auto-protect them, and
            # initialize rejects volumes whose smas_protection is unset
            # ("offline or restricted"). The SVM root cannot be SM-as protected
            # and is excluded (is_root=False).
            self._protect_source_volumes(src_client, src_vserver)

            # Step 6: initialize the relationship.
            dest_client.update_snapmirror_state(
                relationship_uuid, state=init_state)

            # Single best-effort read (not a poll) of the post-init replica
            # status; the periodic task confirms the eventual in_sync.
            relationship = dest_client.get_svm_snapmirror_by_id(
                relationship_uuid,
                fields='state,healthy,unhealthy_reason')
        except Exception:
            # Best-effort teardown of what we created so a retry starts clean;
            # cleanup failures must not mask the original error.
            self._cleanup_failed_replica_create(
                src_client, dest_client, dest_backend, src_vserver,
                dp_dest_svm_name, relationship_uuid, peer_created, svm_created)
            msg = _('Could not create the share server replica '
                    'between source SVM %(src)s and destination SVM '
                    '%(dst)s.')
            msg_args = {'src': src_vserver, 'dst': dp_dest_svm_name}
            LOG.exception(msg, msg_args)
            raise exception.NetAppException(msg % msg_args)

        # Step 6: return without waiting for baseline transfer.
        backend_details = {'vserver_name': dp_dest_svm_name}
        if replication_policy == na_utils.SMAS_POLICY_NAME:
            source_backend_details = source_share_server.get(
                'backend_details') or {}
            source_ports = source_backend_details.get('ports')
            if source_ports is not None:
                backend_details['ports'] = source_ports

        return {
            'relationship_uuid': relationship_uuid,
            'replica_status': self.map_snapmirror_state_to_replica_status(
                relationship),
            'backend_details': backend_details,
        }

    def _protect_source_volumes(self, src_client, src_vserver):
        """Mark the source SVM's data volumes smas_protection=protected.

        Required before initializing an SM-as relationship created with
        create_destination=False -- ONTAP does not auto-protect the volumes in
        that mode, and initialize rejects data volumes whose smas_protection is
        unset. The SVM root volume is left untouched: ONTAP rejects any
        smas_protection change on the root (error 32833683) and does not
        require it to be set.
        """
        data_volumes = src_client._get_volumes_on_svm(
            src_vserver, is_root=False)
        for volume in data_volumes:
            src_client.patch_volume(
                src_vserver, volume['name'],
                {'smas_protection': na_utils.SMAS_PROTECTION_PROTECTED})

    def _cleanup_failed_replica_create(self, src_client, dest_client,
                                       dest_backend, src_vserver,
                                       dp_dest_svm_name, relationship_uuid,
                                       peer_created, svm_created):
        """Best-effort teardown of a partial replica create; never raises.

        Tears down, in reverse order of creation, the SnapMirror relationship,
        the SVM peer, and the dp-destination SVM we created, so a failed create
        leaves nothing behind and a retry starts clean.
        """
        if relationship_uuid:
            try:
                dest_client.delete_snapmirror_relationship(relationship_uuid)
            except Exception:
                LOG.exception("Cleanup: failed to delete SnapMirror "
                              "relationship %s.", relationship_uuid)
        if peer_created:
            try:
                dest_client.delete_vserver_peer(dp_dest_svm_name, src_vserver)
            except Exception:
                LOG.exception("Cleanup: failed to delete SVM peer between "
                              "%(dst)s and %(src)s.",
                              {'dst': dp_dest_svm_name, 'src': src_vserver})
        if svm_created:
            try:
                dp_dest_client = get_client_for_backend(
                    dest_backend, vserver_name=dp_dest_svm_name,
                    force_rest_client=True)
                dest_client.delete_vserver(dp_dest_svm_name, dp_dest_client)
            except Exception:
                LOG.exception("Cleanup: failed to delete dp-destination SVM "
                              "%s; manual removal on the backend may be "
                              "required.", dp_dest_svm_name)

    _SVM_REPLICATION_INIT_STATES = {
        'sync': na_utils.SM_IN_SYNC_STATE,
        'async': na_utils.SM_SNAPMIRRORED_STATE,
    }

    def _get_svm_relationship_init_state(self, replication_type):
        """Returns the SnapMirror init state for a replication type.

        :param replication_type: 'sync' for SM-as NAS, 'async' for SVM-DR.
        """
        init_state = self._SVM_REPLICATION_INIT_STATES.get(replication_type)
        if init_state is None:
            msg = _("Unsupported share server replication type: '%s'.")
            raise exception.NetAppException(msg % replication_type)
        return init_state

    def _validate_smas_prerequisites(self, src_client, dest_client,
                                     source_cluster_name,
                                     destination_cluster_name):
        """Validates ONTAP version, cluster peering and mediator for SM-as.

        :param src_client: REST client for the source cluster.
        :param dest_client: REST client for the destination cluster.
        :param source_cluster_name: name of the source cluster.
        :param destination_cluster_name: name of the destination cluster.
        """
        clusters = ((src_client, source_cluster_name),
                    (dest_client, destination_cluster_name))
        for client, cluster_name in clusters:
            version = client.get_ontap_version(cached=False)
            if version['version-tuple'] < na_utils.SMAS_MIN_ONTAP_VERSION:
                msg = _("SMas NAS requires ONTAP 9.19.1 or later on both "
                        "clusters. Cluster '%(cluster)s' is running "
                        "'%(version)s', which is not supported.")
                raise exception.NetAppException(
                    msg % {'cluster': cluster_name,
                           'version': version['version']})

        src_client.validate_cluster_peering(destination_cluster_name)
        mediators = src_client.get_cluster_mediators(
            peer_cluster_name=destination_cluster_name)
        validate_mediator_reachable(destination_cluster_name, mediators)

    def _get_matching_aggregates(self, client, config):
        """Returns destination aggregates matching the configured pattern.

        :param client: REST client for the destination cluster.
        :param config: configuration object for the destination backend.
        """
        pattern = config.netapp_aggregate_name_search_pattern
        return [name for name in client.list_non_root_aggregates()
                if re.match(pattern, name)]

    def map_snapmirror_state_to_replica_status(self, relationship):
        """Maps an ONTAP SnapMirror relationship to a Manila replica status.

        :param relationship: SnapMirror relationship record carrying 'state',
            'healthy' and optionally 'unhealthy_reason'.
        """
        state = relationship.get('state')
        healthy = relationship.get('healthy')
        synced_states = (na_utils.SM_IN_SYNC_STATE,
                         na_utils.SM_SNAPMIRRORED_STATE)
        if state in synced_states and healthy is True:
            return constants.REPLICA_STATE_IN_SYNC

        # ONTAP returns unhealthy_reason as a list of
        # {arguments, code, message}; log the human-readable messages.
        unhealthy_reason = relationship.get('unhealthy_reason')
        if unhealthy_reason:
            reasons = '; '.join(
                r.get('message', '') for r in unhealthy_reason)
            LOG.warning(
                'SnapMirror relationship not yet synchronized '
                '(state=%(state)s, healthy=%(healthy)s): %(reason)s.',
                {'state': state, 'healthy': healthy, 'reason': reasons})
        return constants.REPLICA_STATE_OUT_OF_SYNC

    def get_snapmirrors_svm(self, source_share_server, dest_share_server):
        """Get SnapMirrors between two vServers."""

        dest_client, dest_vserver = self.get_client_and_vserver_name(
            dest_share_server)
        src_vserver = self.get_vserver_from_share_server(source_share_server)

        snapmirrors = dest_client.get_snapmirrors_svm(
            source_vserver=src_vserver, dest_vserver=dest_vserver,
            desired_attributes=['relationship-status',
                                'mirror-state',
                                'last-transfer-end-timestamp'])
        return snapmirrors

    def get_snapmirror_destinations_svm(self, source_share_server,
                                        dest_share_server):
        """Get SnapMirrors between two vServers."""

        dest_client, dest_vserver = self.get_client_and_vserver_name(
            dest_share_server)
        src_vserver = self.get_vserver_from_share_server(source_share_server)

        snapmirrors = dest_client.get_snapmirror_destinations_svm(
            source_vserver=src_vserver, dest_vserver=dest_vserver)
        return snapmirrors

    def update_snapmirror_svm(self, source_share_server, dest_share_server):
        """Schedule a SnapMirror update to happen on the backend."""

        dest_client, dest_vserver = self.get_client_and_vserver_name(
            dest_share_server)
        src_vserver = self.get_vserver_from_share_server(source_share_server)

        # Update SnapMirror
        dest_client.update_snapmirror_svm(src_vserver, dest_vserver)

    def quiesce_and_break_snapmirror_svm(self, source_share_server,
                                         dest_share_server):
        """Abort and break a SnapMirror relationship between vServers.

        1. Quiesce SnapMirror
        2. Break SnapMirror
        """
        dest_client, dest_vserver = self.get_client_and_vserver_name(
            dest_share_server)
        src_vserver = self.get_vserver_from_share_server(source_share_server)

        # 1. Attempt to quiesce, then abort
        self.quiesce_then_abort_svm(source_share_server, dest_share_server)

        # 2. Break SnapMirror
        dest_client.break_snapmirror_svm(src_vserver, dest_vserver)

    def cancel_snapmirror_svm(self, source_share_server, dest_share_server):
        """Cancels SnapMirror relationship between vServers."""

        dest_backend = share_utils.extract_host(dest_share_server['host'],
                                                level='backend_name')
        dest_config = get_backend_configuration(dest_backend)
        server_timeout = (
            dest_config.netapp_server_migration_state_change_timeout)
        dest_client, dest_vserver = self.get_client_and_vserver_name(
            dest_share_server)

        snapmirrors = self.get_snapmirrors_svm(source_share_server,
                                               dest_share_server)
        if snapmirrors:
            # 1. Attempt to quiesce and break snapmirror
            self.quiesce_and_break_snapmirror_svm(source_share_server,
                                                  dest_share_server)

            # NOTE(dviroel): Lets wait until the destination vserver be
            # promoted to 'default' and state 'running', before starting
            # shutting down the source
            self.wait_for_vserver_state(dest_vserver, dest_client,
                                        subtype='default', state='running',
                                        operational_state='stopped',
                                        timeout=server_timeout)
            # 2. Delete SnapMirror
            self.delete_snapmirror_svm(source_share_server, dest_share_server)
        else:
            dest_info = dest_client.get_vserver_info(dest_vserver)
            if dest_info is None:
                # NOTE(dviroel): Nothing to cancel since the destination does
                # not exist.
                return
            if dest_info.get('subtype') == 'dp_destination':
                # NOTE(dviroel): Can be a corner case where no snapmirror
                # relationship was found but the destination vserver is stuck
                # in DP mode. We need to convert it to 'default' to release
                # its resources later.
                self.convert_svm_to_default_subtype(dest_vserver, dest_client,
                                                    timeout=server_timeout)

    def convert_svm_to_default_subtype(self, vserver_name, client,
                                       is_dest_path=True, timeout=300):
        interval = 10
        retries = (timeout / interval or 1)

        @utils.retry(retry_param=exception.VserverNotReady,
                     interval=interval,
                     retries=retries,
                     backoff_rate=1)
        def wait_for_state():
            vserver_info = client.get_vserver_info(vserver_name)
            if vserver_info is None:
                LOG.info('Vserver %s no longer exists; treating as already '
                         'converted to default subtype.', vserver_name)
                return
            if vserver_info.get('subtype') != 'default':
                if is_dest_path:
                    client.break_snapmirror_svm(dest_vserver=vserver_name)
                else:
                    client.break_snapmirror_svm(source_vserver=vserver_name)
                raise exception.VserverNotReady(vserver=vserver_name)
        try:
            wait_for_state()
        except exception.VserverNotReady:
            msg = _("Vserver %s did not reach the expected state. Retries "
                    "exhausted. Aborting.") % vserver_name
            raise exception.NetAppException(message=msg)

    def delete_snapmirror_svm(self, src_share_server, dest_share_server,
                              release=True):
        """Ensures all information about a SnapMirror relationship is removed.

        1. Abort SnapMirror
        2. Delete the SnapMirror
        3. Release SnapMirror to cleanup SnapMirror metadata and snapshots
        """
        src_client, src_vserver = self.get_client_and_vserver_name(
            src_share_server)
        dest_client, dest_vserver = self.get_client_and_vserver_name(
            dest_share_server)
        # 1. Abort any ongoing transfers
        try:
            dest_client.abort_snapmirror_svm(src_vserver, dest_vserver)
        except netapp_api.NaApiError:
            # SnapMirror is already deleted
            pass

        # 2. Delete SnapMirror Relationship and cleanup destination snapshots
        try:
            dest_client.delete_snapmirror_svm(src_vserver, dest_vserver)
        except netapp_api.NaApiError as e:
            with excutils.save_and_reraise_exception() as exc_context:
                if (e.code == netapp_api.EOBJECTNOTFOUND or
                        e.code == netapp_api.ESOURCE_IS_DIFFERENT or
                        "(entry doesn't exist)" in e.message):
                    LOG.info('No snapmirror relationship to delete')
                    exc_context.reraise = False

        # 3. Release SnapMirror
        if release:
            src_backend = share_utils.extract_host(src_share_server['host'],
                                                   level='backend_name')
            src_config = get_backend_configuration(src_backend)
            release_timeout = (
                src_config.netapp_snapmirror_release_timeout)
            self.wait_for_snapmirror_release_svm(src_vserver,
                                                 dest_vserver,
                                                 src_client,
                                                 timeout=release_timeout)

    def wait_for_vserver_state(self, vserver_name, client, state=None,
                               operational_state=None, subtype=None,
                               timeout=300):
        interval = 10
        retries = (timeout / interval or 1)

        expected = {}
        if state:
            expected['state'] = state
        if operational_state:
            expected['operational_state'] = operational_state
        if subtype:
            expected['subtype'] = subtype

        @utils.retry(retry_param=exception.VserverNotReady,
                     interval=interval,
                     retries=retries,
                     backoff_rate=1)
        def wait_for_state():
            vserver_info = client.get_vserver_info(vserver_name)
            if not all(item in vserver_info.items() for
                       item in expected.items()):
                raise exception.VserverNotReady(vserver=vserver_name)
        try:
            wait_for_state()
        except exception.VserverNotReady:
            msg = _("Vserver %s did not reach the expected state. Retries "
                    "exhausted. Aborting.") % vserver_name
            raise exception.NetAppException(message=msg)

    def wait_for_snapmirror_release_svm(self, source_vserver, dest_vserver,
                                        src_client, timeout=300):
        interval = 10
        retries = (timeout / interval or 1)

        @utils.retry(retry_param=exception.NetAppException,
                     interval=interval,
                     retries=retries,
                     backoff_rate=1)
        def release_snapmirror():
            snapmirrors = src_client.get_snapmirror_destinations_svm(
                source_vserver=source_vserver, dest_vserver=dest_vserver)
            if not snapmirrors:
                LOG.debug("No snapmirrors to be released in source location.")
            else:
                try:
                    src_client.release_snapmirror_svm(source_vserver,
                                                      dest_vserver)
                except netapp_api.NaApiError as e:
                    if (e.code == netapp_api.EOBJECTNOTFOUND or
                            e.code == netapp_api.ESOURCE_IS_DIFFERENT or
                            "(entry doesn't exist)" in e.message):
                        LOG.debug('Snapmirror relationship does not exists '
                                  'anymore.')

                msg = _('Snapmirror release sent to source vserver. We will '
                        'wait for it to be released.')
                raise exception.NetAppException(vserver=msg)

        try:
            release_snapmirror()
        except exception.NetAppException:
            msg = _("Unable to release the snapmirror from source vserver %s. "
                    "Retries exhausted. Aborting") % source_vserver
            raise exception.NetAppException(message=msg)

    def wait_for_mount_replica(self, vserver_client, share_name, timeout=300,
                               mount_point_name=None):
        """Mount a replica share that is waiting for snapmirror initialize.

        Polls the SnapMirror relationship state and only retries the mount
        while the relationship is genuinely still initializing. Fails fast
        on terminal SnapMirror errors instead of spinning the full timeout
        on a doomed mount and surfacing a misleading "snapmirror initialize"
        message.

        Sync (Sync, StrictSync) and async (MirrorAllSnapshots / DP) have
        different state machines, so each is checked accordingly:
          - sync: ready when relationship-status == 'insync' and
            mirror-state == 'snapmirrored'
          - async DP: ready when relationship-status == 'idle' and
            mirror-state == 'snapmirrored'
          - either: still progressing while relationship-status is
            'transferring' or mirror-state is 'uninitialized' with no
            last-transfer-error
        """

        interval = 10
        retries = (timeout // interval or 1)

        sm_attrs = ['relationship-status', 'mirror-state', 'policy-type',
                    'last-transfer-error']
        sync_policy_types = (na_utils.ZAPI_SYNC_POLICY_TYPE_NAME,
                             na_utils.ZAPI_STRICT_SYNC_POLICY_TYPE_NAME)

        def _snapmirror_state_says_initializing():
            """Inspect the SnapMirror relationship targeting this volume.

            Returns (still_initializing, terminal_error_msg). If the state
            can't be determined (no relationship found, ZAPI failure), both
            are None and the caller falls back to the mount-error heuristic.
            """
            try:
                snapmirrors = vserver_client.get_snapmirrors(
                    dest_volume=share_name, desired_attributes=sm_attrs)
            except netapp_api.NaApiError:
                return None, None
            if not snapmirrors:
                return None, None
            sm = snapmirrors[0]
            policy_type = sm.get('policy-type')
            mirror_state = sm.get('mirror-state')
            rel_status = sm.get('relationship-status')
            last_err = sm.get('last-transfer-error')

            if policy_type in sync_policy_types:
                if rel_status == 'insync' and mirror_state == 'snapmirrored':
                    return False, None
                if rel_status in (
                    'preparing', 'transferring', 'finalizing') or (
                        mirror_state == 'uninitialized' and not last_err):
                    return True, None
                return False, last_err or (
                    'SnapMirror Sync relationship is in state '
                    'mirror-state=%s, relationship-status=%s'
                    % (mirror_state, rel_status))
            # async DP
            if rel_status == 'idle' and mirror_state == 'snapmirrored':
                return False, None
            if rel_status == 'transferring':
                return True, None
            if last_err:
                return False, last_err
            return None, None

        junction_path = ('/%s' % mount_point_name
                         if mount_point_name
                         else None)

        @utils.retry(exception.ShareBusyException, interval=interval,
                     retries=retries, backoff_rate=1)
        def try_mount_volume():
            still_initializing, terminal_err = (
                _snapmirror_state_says_initializing())
            if terminal_err:
                msg = _('Unable to mount share %(name)s: SnapMirror '
                        'relationship is in a terminal state and will not '
                        'become ready. Detail: %(err)s') % {
                    'name': share_name, 'err': terminal_err}
                LOG.error(msg)
                raise exception.NetAppException(message=msg)
            try:
                vserver_client.mount_volume(share_name, junction_path)
            except netapp_api.NaApiError as e:
                undergoing_snap_init = 'snapmirror initialize'
                msg_args = {'name': share_name, 'err_msg': e.message}
                # Prefer the SnapMirror state signal over the error string;
                # fall back to the historical substring match when state is
                # unknown.
                is_initializing = (
                    still_initializing
                    if still_initializing is not None
                    else (e.code == netapp_api.EAPIERROR
                          and undergoing_snap_init in e.message))
                if is_initializing:
                    msg = _('The share %(name)s is undergoing a snapmirror '
                            'initialize. Will retry the operation.') % msg_args
                    LOG.warning(msg)
                    raise exception.ShareBusyException(reason=msg)
                else:
                    msg = _("Unable to perform mount operation for the share "
                            "%(name)s. Caught an unexpected error. Not "
                            "retrying. %(err_msg)s") % msg_args
                    LOG.exception(msg)
                    raise exception.NetAppException(message=msg)

        try:
            try_mount_volume()
        except exception.ShareBusyException:
            msg_args = {'name': share_name}
            msg = _("Unable to perform mount operation for the share %(name)s "
                    "because a snapmirror initialize operation is still in "
                    "progress. Retries exhausted. Not retrying.") % msg_args
            raise exception.NetAppException(message=msg)

    def wait_for_snapmirror_out_of_sync_then_release(
            self, src_vserver, dest_vserver, src_volume_name,
            dest_volume_name, relationship_info_only, src_client,
            timeout=300):
        """Wait for the source entry to reach OutOfSync then release it.

        After deleting the dest SnapMirror relationship, the source endpoint
        still holds a relationship record and base snapshots. The source entry
        transitions from InSync to OutOfSync once ONTAP's background health
        monitor detects the dest is gone (~2 min). Plain release_snapmirror_vol
        succeeds once the entry is OutOfSync; releasing before that triggers
        a 'Group Update failed' (13001) error from the sync engine.
        """
        interval = 10
        retries = (timeout // interval or 1)
        out_of_sync_statuses = ('out-of-sync', 'outofsync', 'broken-off',
                                'idle')

        @utils.retry(exception.NetAppException, interval=interval,
                     retries=retries, backoff_rate=1)
        def release_when_out_of_sync():
            dests = src_client.get_snapmirror_destinations(
                source_vserver=src_vserver, dest_vserver=dest_vserver,
                source_volume=src_volume_name, dest_volume=dest_volume_name)
            if not dests:
                LOG.debug('Source snapmirror destination entry already gone '
                          'for volume %s.', src_volume_name)
                return
            status = dests[0].get('relationship-status', '')
            if status.lower() not in out_of_sync_statuses:
                msg = (_('Source snapmirror entry for volume %(vol)s is '
                         '%(status)s, waiting for OutOfSync before '
                         'release.') % {'vol': src_volume_name,
                                        'status': status})
                raise exception.NetAppException(message=msg)
            # Entry is OutOfSync: release it now.
            try:
                src_client.release_snapmirror_vol(
                    src_vserver, src_volume_name, dest_vserver,
                    dest_volume_name,
                    relationship_info_only=relationship_info_only)
            except netapp_api.NaApiError as e:
                if (e.code == netapp_api.EOBJECTNOTFOUND or
                        e.code == netapp_api.ESOURCE_IS_DIFFERENT or
                        "(entry doesn't exist)" in e.message):
                    LOG.debug('Snapmirror source entry already gone for '
                              'volume %s.', src_volume_name)
                else:
                    raise
            # Poll until the entry is gone after release.
            dests = src_client.get_snapmirror_destinations(
                source_vserver=src_vserver, dest_vserver=dest_vserver,
                source_volume=src_volume_name, dest_volume=dest_volume_name)
            if dests:
                msg = (_('Snapmirror source entry for volume %s not yet '
                         'released. Waiting.') % src_volume_name)
                raise exception.NetAppException(message=msg)

        try:
            release_when_out_of_sync()
        except exception.NetAppException:
            LOG.warning('Unable to release snapmirror source entry for '
                        'volume %s within timeout. Base snapshots may '
                        'remain on the source volume.', src_volume_name)

    def wait_for_snapmirror_quiesced(self, dest_client, src_vserver,
                                     src_volume_name, dest_vserver,
                                     dest_volume_name, timeout=300):
        """Wait until the dest SnapMirror entry reaches quiesced/paused.

        :raises NetAppException: if the entry does not reach the
            quiesced/paused state within the timeout.
        """
        interval = 5
        retries = int(timeout / interval) or 1

        @utils.retry(retry_param=exception.ReplicationException,
                     interval=interval,
                     retries=retries,
                     backoff_rate=1)
        def check_quiesced():
            snapmirror = dest_client.get_snapmirrors(
                source_vserver=src_vserver, dest_vserver=dest_vserver,
                source_volume=src_volume_name, dest_volume=dest_volume_name,
                desired_attributes=['relationship-status', 'mirror-state'])
            if not snapmirror:
                return
            if snapmirror[0].get('relationship-status') not in ['quiesced',
                                                                'paused']:
                raise exception.ReplicationException(
                    reason="Snapmirror relationship is not quiesced.")

        try:
            check_quiesced()
        except exception.ReplicationException:
            msg = _(
                "Snapmirror relationship from %(src)s to %(dest)s did not"
                "reach the quiesced state within %(timeout)s seconds."
            ) % {
                "src": src_volume_name,
                "dest": dest_volume_name,
                "timeout": timeout,
            }
            raise exception.NetAppException(message=msg)

    def wait_for_snapmirror_release_vol(self, src_vserver, dest_vserver,
                                        src_volume_name, dest_volume_name,
                                        relationship_info_only, src_client,
                                        timeout=300):
        interval = 10
        retries = (timeout / interval or 1)

        @utils.retry(exception.NetAppException, interval=interval,
                     retries=retries, backoff_rate=1)
        def release_snapmirror():
            snapmirrors = src_client.get_snapmirror_destinations(
                source_vserver=src_vserver, dest_vserver=dest_vserver,
                source_volume=src_volume_name, dest_volume=dest_volume_name)
            if not snapmirrors:
                LOG.debug("No snapmirrors to be released in source volume.")
            else:
                try:
                    src_client.release_snapmirror_vol(
                        src_vserver, src_volume_name, dest_vserver,
                        dest_volume_name,
                        relationship_info_only=relationship_info_only)
                except netapp_api.NaApiError as e:
                    if (e.code == netapp_api.EOBJECTNOTFOUND or
                            e.code == netapp_api.ESOURCE_IS_DIFFERENT or
                            "(entry doesn't exist)" in e.message):
                        LOG.debug('Snapmirror relationship does not exist '
                                  'anymore.')

                msg = _('Snapmirror release sent to source volume. Waiting '
                        'until it has been released.')
                raise exception.NetAppException(vserver=msg)

        try:
            release_snapmirror()
        except exception.NetAppException:
            msg = _("Unable to release the snapmirror from source volume %s. "
                    "Retries exhausted. Aborting") % src_volume_name
            raise exception.NetAppException(message=msg)

    def wait_for_snapmirror_delete(self, dest_client, src_vserver,
                                   src_volume_name, dest_vserver,
                                   dest_volume_name, timeout=300):
        """Wait until the SnapMirror relationship is gone on the destination.

        delete_snapmirror_vol is asynchronous on ONTAP; polling here prevents
        a subsequent volume-destroy from being rejected with 'volume is in one
        or more SnapMirror relationships'.
        """
        interval = 10
        retries = int(timeout / interval or 1)

        @utils.retry(exception.NetAppException, interval=interval,
                     retries=retries, backoff_rate=1)
        def check_deleted():
            snapmirrors = dest_client.get_snapmirrors(
                source_vserver=src_vserver,
                source_volume=src_volume_name,
                dest_vserver=dest_vserver,
                dest_volume=dest_volume_name)
            if snapmirrors:
                msg = _('SnapMirror relationship for destination volume '
                        '%(vol)s not yet removed. Waiting.') % {
                    'vol': dest_volume_name}
                raise exception.NetAppException(message=msg)
            LOG.debug('SnapMirror relationship for destination volume %s '
                      'confirmed removed.', dest_volume_name)

        try:
            check_deleted()
        except exception.NetAppException:
            msg = _("SnapMirror relationship for destination volume %s was "
                    "not removed within the timeout. The volume may still "
                    "be in a SnapMirror relationship.") % dest_volume_name
            LOG.warning(msg)

    def has_leftover_source_snapmirrors(self, replica, replica_list):
        """Check for stale relationships where replica is still the source."""
        src_vol_name, src_vserver, src_backend = (
            self.get_backend_info_for_share(replica))
        try:
            src_client = get_client_for_backend(src_backend,
                                                vserver_name=src_vserver)
        except Exception:
            LOG.debug('Could not reach source backend %(backend)s to check '
                      'for leftover snapmirror relationships for replica '
                      '%(replica)s.',
                      {'backend': src_backend, 'replica': replica['id']})
            return False

        # Only pairings with other known replicas are ours to clean up.
        expected_dest_volumes = {
            self.get_backend_info_for_share(r)[0]
            for r in replica_list if r['id'] != replica['id']}

        try:
            destinations = src_client.get_snapmirror_destinations(
                source_vserver=src_vserver, source_volume=src_vol_name)
        except netapp_api.NaApiError:
            LOG.exception('Error listing snapmirror destinations for replica '
                          '%s.', replica['id'])
            return False

        for destination in destinations:
            if destination.get('destination-volume') in expected_dest_volumes:
                LOG.debug('Found leftover source snapmirror relationship for '
                          'replica %(replica)s to destination volume '
                          '%(vol)s.',
                          {'replica': replica['id'],
                           'vol': destination.get('destination-volume')})
                return True
        return False

    def cleanup_previous_snapmirror_relationships(self, replica, replica_list):
        """Cleanup previous snapmirrors relationships for replica."""
        LOG.debug("Cleaning up old snapmirror relationships for replica %s.",
                  replica['id'])
        src_vol_name, src_vserver, src_backend = (
            self.get_backend_info_for_share(replica))
        src_client = get_client_for_backend(src_backend,
                                            vserver_name=src_vserver)

        # replica_list may contain the replica we are trying to clean up
        destinations = (r for r in replica_list if r['id'] != replica['id'])

        for destination in destinations:
            dest_vol_name, dest_vserver, _ = (
                self.get_backend_info_for_share(destination))
            try:
                src_client.release_snapmirror_vol(
                    src_vserver, src_vol_name, dest_vserver, dest_vol_name)
            except netapp_api.NaApiError as e:
                if (e.code == netapp_api.EOBJECTNOTFOUND or
                        e.code == netapp_api.ESOURCE_IS_DIFFERENT or
                        "(entry doesn't exist)" in e.message):
                    LOG.debug(
                        'Snapmirror destination %s no longer exists for '
                        'replica %s.', destination['id'], replica['id'])
                else:
                    LOG.exception(
                        'Error releasing snapmirror destination %s for '
                        'replica %s.', destination['id'], replica['id'])

    def get_most_available_aggr_of_vserver(self, vserver_client):
        """Get most available aggregate"""
        aggrs_space_attr = vserver_client.get_vserver_aggregate_capacities()
        if not aggrs_space_attr:
            return None
        aggr_list = list(aggrs_space_attr.keys())
        most_available_aggr = aggr_list[0]
        for aggr in aggr_list:
            if (aggrs_space_attr.get(aggr).get('available')
                    > aggrs_space_attr.get(
                        most_available_aggr).get('available')):
                most_available_aggr = aggr
        return most_available_aggr

    def initialize_and_wait_snapmirror_vol(self, vserver_client,
                                           source_vserver, source_volume,
                                           dest_vserver, dest_volume,
                                           source_snapshot=None,
                                           transfer_priority=None,
                                           timeout=300):
        """Initialize and wait for SnapMirror relationship"""
        interval = 10
        retries = (timeout / interval or 1)
        vserver_client.initialize_snapmirror_vol(
            source_vserver,
            source_volume,
            dest_vserver,
            dest_volume,
            source_snapshot=source_snapshot,
            transfer_priority=transfer_priority,
        )

        @utils.retry(exception.NetAppException, interval=interval,
                     retries=retries, backoff_rate=1)
        def wait_for_initialization():
            source_path = f"{source_vserver}:{source_volume}"
            des_path = f"{dest_vserver}:{dest_volume}"
            snapmirror_info = vserver_client.get_snapmirrors(
                source_path=source_path, dest_path=des_path)
            relationship_status = snapmirror_info[0].get("relationship-status")
            if relationship_status == "idle":
                return
            else:
                msg = (_('Snapmirror relationship status is: %s. Waiting '
                         'until it has been initialized.') %
                       relationship_status)
                raise exception.NetAppException(message=msg)

        try:
            wait_for_initialization()
        except exception.NetAppException:
            msg = _("Timed out while wait for SnapMirror relationship to "
                    "be initialized")
            raise exception.NetAppException(message=msg)

    @na_utils.trace
    def delete_svm_snapmirror_relationship(self, src_share_server,
                                           dest_share_server):
        """Delete SVM SnapMirror relationship on destination cluster.

        Performs a full destination-side delete of the SVM-scoped SnapMirror
        relationship. The underlying REST call is asynchronous; the client
        waits for the job to complete. 404 (relationship already gone) is
        treated as success.

        :param src_share_server: source share server dict.
        :param dest_share_server: destination (replica) share server dict.
        """
        # NOTE: The SVM SnapMirror relationship lookup/delete below is only
        # implemented on the REST client. Force a REST client so the SM-as
        # delete flow works on backends still configured with
        # netapp_use_legacy_client (ZAPI).
        dest_backend, __ = self.get_backend_name_and_config_obj(
            dest_share_server.get('host'))
        dest_vserver = self.get_vserver_from_share_server(dest_share_server)
        dest_client = get_client_for_backend(
            dest_backend, vserver_name=dest_vserver, force_rest_client=True)
        _, src_vserver = self.get_client_and_vserver_name(
            src_share_server)

        src_path = src_vserver + ':'
        dest_path = dest_vserver + ':'
        snapmirrors = dest_client.get_snapmirror_relationships(
            src_path, dest_path, fields='uuid')
        if not snapmirrors:
            LOG.debug('No SVM SnapMirror relationship found between source '
                      'vserver %(src)s and destination vserver %(dest)s.',
                      {'src': src_vserver, 'dest': dest_vserver})
            return

        rel_uuid = snapmirrors[0].get('uuid')
        if not rel_uuid:
            LOG.warning('SnapMirror relationship found but UUID is missing.'
                        'Skipping relationship delete.')
            return

        LOG.debug('Deleting SVM SnapMirror relationship %(uuid)s '
                  'from source vserver %(src)s to destination vserver '
                  '%(dest)s.', {'uuid': rel_uuid, 'src': src_vserver,
                                'dest': dest_vserver})
        dest_client.delete_snapmirror_relationship(rel_uuid)
        LOG.info('Deleted SVM SnapMirror relationship %(uuid)s '
                 'from source vserver %(src)s to destination vserver '
                 '%(dest)s.', {'uuid': rel_uuid, 'src': src_vserver,
                               'dest': dest_vserver})
