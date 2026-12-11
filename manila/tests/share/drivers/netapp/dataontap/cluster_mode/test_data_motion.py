# Copyright (c) 2015 Alex Meade.  All rights reserved.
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

import copy
import time
from unittest import mock

import ddt
from oslo_config import cfg

from manila.common import constants
from manila import exception
from manila.share import configuration
from manila.share import driver
from manila.share.drivers.netapp.dataontap.client import api as netapp_api
from manila.share.drivers.netapp.dataontap.client import client_cmode
from manila.share.drivers.netapp.dataontap.cluster_mode import data_motion
from manila.share.drivers.netapp import options as na_opts
from manila.share.drivers.netapp import utils as na_utils
from manila.share import utils as share_utils
from manila import test
from manila.tests.share.drivers.netapp.dataontap.client import fakes as c_fake
from manila.tests.share.drivers.netapp.dataontap import fakes as fake
from manila.tests.share.drivers.netapp import fakes as na_fakes


CONF = cfg.CONF


@ddt.ddt
class NetAppCDOTDataMotionTestCase(test.TestCase):

    def setUp(self):
        super(NetAppCDOTDataMotionTestCase, self).setUp()
        self.backend = 'backend1'
        self.force_rest_client = False
        self.mock_cmode_client = self.mock_object(client_cmode,
                                                  "NetAppCmodeClient",
                                                  mock.Mock())
        self.config = configuration.Configuration(driver.share_opts,
                                                  config_group=self.backend)
        self.config.append_config_values(na_opts.netapp_cluster_opts)
        self.config.append_config_values(na_opts.netapp_connection_opts)
        self.config.append_config_values(na_opts.netapp_basicauth_opts)
        self.config.append_config_values(na_opts.netapp_certificateauth_opts)
        self.config.append_config_values(na_opts.netapp_transport_opts)
        self.config.append_config_values(na_opts.netapp_support_opts)
        self.config.append_config_values(na_opts.netapp_provisioning_opts)
        self.config.append_config_values(na_opts.netapp_data_motion_opts)
        CONF.set_override("share_backend_name", self.backend,
                          group=self.backend)
        CONF.set_override("netapp_transport_type", "https",
                          group=self.backend)
        CONF.set_override("netapp_login", "fake_user",
                          group=self.backend)
        CONF.set_override("netapp_password", "fake_password",
                          group=self.backend)
        CONF.set_override("netapp_server_hostname", "fake.hostname",
                          group=self.backend)
        CONF.set_override("netapp_server_port", 8866,
                          group=self.backend)
        CONF.set_override("netapp_ssl_cert_path", "/etc/ssl/certs",
                          group=self.backend)
        CONF.set_override("netapp_private_key_file", "fake_private_key.pem",
                          group=self.backend)
        CONF.set_override("netapp_certificate_file", "fake_cert.pem",
                          group=self.backend)
        CONF.set_override("netapp_ca_certificate_file", "fake_ca_cert.crt",
                          group=self.backend)
        CONF.set_override("netapp_certificate_host_validation", False,
                          group=self.backend)

    def test_get_client_for_backend(self):
        self.mock_object(data_motion, "get_backend_configuration",
                         mock.Mock(return_value=self.config))

        data_motion.get_client_for_backend(self.backend,
                                           self.force_rest_client)

        self.mock_cmode_client.assert_called_once_with(
            hostname='fake.hostname', password='fake_password',
            username='fake_user', transport_type='https', port=8866,
            ssl_cert_path='/etc/ssl/certs', trace=mock.ANY, vserver=None,
            private_key_file='fake_private_key.pem',
            certificate_file='fake_cert.pem',
            ca_certificate_file='fake_ca_cert.crt',
            certificate_host_validation=False)

    def test_get_client_for_backend_with_vserver(self):
        self.mock_object(data_motion, "get_backend_configuration",
                         mock.Mock(return_value=self.config))

        CONF.set_override("netapp_vserver", 'fake_vserver',
                          group=self.backend)

        data_motion.get_client_for_backend(self.backend)

        self.mock_cmode_client.assert_called_once_with(
            hostname='fake.hostname', password='fake_password',
            username='fake_user', transport_type='https', port=8866,
            ssl_cert_path='/etc/ssl/certs', trace=mock.ANY,
            vserver='fake_vserver',
            private_key_file='fake_private_key.pem',
            certificate_file='fake_cert.pem',
            ca_certificate_file='fake_ca_cert.crt',
            certificate_host_validation=False)

    def test_get_client_for_host(self):
        mock_extract_host = self.mock_object(
            share_utils, 'extract_host',
            mock.Mock(return_value=fake.BACKEND_NAME))
        mock_get_client = self.mock_object(
            data_motion, 'get_client_for_backend',
            mock.Mock(return_value=self.mock_cmode_client))

        returned_client = data_motion.get_client_for_host(
            fake.HOST_NAME)

        mock_extract_host.assert_called_once_with(
            fake.HOST_NAME, level='backend_name')
        mock_get_client.assert_called_once_with(fake.BACKEND_NAME)
        self.assertEqual(returned_client, self.mock_cmode_client)

    def test_get_config_for_backend(self):
        self.mock_object(data_motion, "CONF")
        CONF.set_override("netapp_vserver", 'fake_vserver',
                          group=self.backend)
        data_motion.CONF.list_all_sections.return_value = [self.backend]

        config = data_motion.get_backend_configuration(self.backend)

        self.assertEqual('fake_vserver', config.netapp_vserver)

    def test_get_config_for_backend_different_backend_name(self):
        self.mock_object(data_motion, "CONF")
        CONF.set_override("netapp_vserver", 'fake_vserver',
                          group=self.backend)
        CONF.set_override("share_backend_name", "fake_backend_name",
                          group=self.backend)
        data_motion.CONF.list_all_sections.return_value = [self.backend]

        config = data_motion.get_backend_configuration(self.backend)

        self.assertEqual('fake_vserver', config.netapp_vserver)
        self.assertEqual('fake_backend_name', config.share_backend_name)

    @ddt.data([], ['fake_backend1', 'fake_backend2'])
    def test_get_config_for_backend_not_configured(self, conf_sections):
        self.mock_object(data_motion, "CONF")
        data_motion.CONF.list_all_sections.return_value = conf_sections

        self.assertRaises(exception.BadConfigurationException,
                          data_motion.get_backend_configuration,
                          self.backend)


@ddt.ddt
class NetAppCDOTDataMotionSessionTestCase(test.TestCase):

    def setUp(self):
        super(NetAppCDOTDataMotionSessionTestCase, self).setUp()
        self.source_backend = 'backend1'
        self.dest_backend = 'backend2'

        config = configuration.Configuration(driver.share_opts,
                                             config_group=self.source_backend)
        config.append_config_values(na_opts.netapp_cluster_opts)
        config.append_config_values(na_opts.netapp_connection_opts)
        config.append_config_values(na_opts.netapp_basicauth_opts)
        config.append_config_values(na_opts.netapp_certificateauth_opts)
        config.append_config_values(na_opts.netapp_transport_opts)
        config.append_config_values(na_opts.netapp_support_opts)
        config.append_config_values(na_opts.netapp_provisioning_opts)
        config.append_config_values(na_opts.netapp_data_motion_opts)

        self.mock_object(data_motion, "get_backend_configuration",
                         mock.Mock(return_value=config))

        self.mock_cmode_client = self.mock_object(client_cmode,
                                                  "NetAppCmodeClient",
                                                  mock.Mock())
        self.dm_session = data_motion.DataMotionSession()
        self.fake_src_share = copy.deepcopy(fake.SHARE)
        self.fake_src_share_server = copy.deepcopy(fake.SHARE_SERVER)
        self.source_vserver = 'source_vserver'
        self.source_backend_name = (
            self.fake_src_share_server['host'].split('@')[1])
        self.fake_src_share_server['backend_details']['vserver_name'] = (
            self.source_vserver
        )
        self.fake_src_share['share_server'] = self.fake_src_share_server
        self.fake_src_share['id'] = 'c02d497a-236c-4852-812a-0d39373e312a'
        self.fake_src_vol_name = 'share_c02d497a_236c_4852_812a_0d39373e312a'
        self.fake_dest_share = copy.deepcopy(fake.SHARE)
        self.fake_dest_share_server = copy.deepcopy(fake.SHARE_SERVER_2)
        self.dest_vserver = 'dest_vserver'
        self.dest_backend_name = (
            self.fake_dest_share_server['host'].split('@')[1])
        self.fake_dest_share_server['backend_details']['vserver_name'] = (
            self.dest_vserver
        )
        self.fake_dest_share['share_server'] = self.fake_dest_share_server
        self.fake_dest_share['id'] = '34fbaf57-745d-460f-8270-3378c2945e30'
        self.fake_dest_vol_name = 'share_34fbaf57_745d_460f_8270_3378c2945e30'

        self.mock_src_client = mock.Mock()
        self.mock_dest_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=[self.mock_dest_client,
                                                self.mock_src_client]))
        self.mock_object(self.dm_session, 'get_client_and_vserver_name',
                         mock.Mock(side_effect=[
                             (self.mock_src_client, self.source_vserver),
                             (self.mock_dest_client, self.dest_vserver)]))

    def test_get_client_and_vserver_name(self):
        dm_session = data_motion.DataMotionSession()
        client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=client))

        result = dm_session.get_client_and_vserver_name(fake.SHARE_SERVER)
        expected = (client,
                    fake.SHARE_SERVER['backend_details']['vserver_name'])

        self.assertEqual(expected, result)
        data_motion.get_client_for_backend.assert_called_once_with(
            fake.BACKEND_NAME, vserver_name=fake.VSERVER1
        )

    @ddt.data(True, False)
    def test_create_snapmirror_mount(self, mount):
        mock_dest_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=mock_dest_client))
        self.mock_object(self.dm_session, 'wait_for_mount_replica')
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_mount_replica_timeout = 30
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))

        self.dm_session.create_snapmirror(self.fake_src_share,
                                          self.fake_dest_share,
                                          'data_protection', mount=mount)

        mock_dest_client.create_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name, 'data_protection', schedule='hourly',
            policy='MirrorAllSnapshots'
        )
        mock_dest_client.initialize_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name, state='snapmirrored'
        )
        if mount:
            self.dm_session.wait_for_mount_replica.assert_called_once_with(
                mock_dest_client, self.fake_dest_vol_name, timeout=30,
                mount_point_name='fake_mp')
        else:
            self.dm_session.wait_for_mount_replica.assert_not_called()

    @ddt.data(True, False)
    def test_create_snapmirror_sync_policy(self, mount):
        mock_dest_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=mock_dest_client))
        self.mock_object(self.dm_session, 'wait_for_mount_replica')
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_mount_replica_timeout = 30
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))

        self.fake_dest_share['metadata'] = {'replication_policy': 'Sync'}

        self.dm_session.create_snapmirror(self.fake_src_share,
                                          self.fake_dest_share,
                                          'data_protection', mount=mount)

        mock_dest_client.create_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name, 'data_protection', schedule=None,
            policy='Sync'
        )
        mock_dest_client.initialize_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name, state='in_sync'
        )
        if mount:
            self.dm_session.wait_for_mount_replica.assert_called_once_with(
                mock_dest_client, self.fake_dest_vol_name, timeout=30,
                mount_point_name='fake_mp')
        else:
            self.dm_session.wait_for_mount_replica.assert_not_called()

    def test_create_snapmirror_svm(self):
        mock_dest_client = mock.Mock()
        self.mock_object(self.dm_session, 'get_client_and_vserver_name',
                         mock.Mock(return_value=(mock_dest_client,
                                                 self.dest_vserver)))
        self.mock_object(self.dm_session, 'get_vserver_from_share_server',
                         mock.Mock(return_value=self.source_vserver))
        policy_name = 'policy_' + self.dest_vserver
        get_snapmirro_policy_name = self.mock_object(
            self.dm_session, '_get_backend_snapmirror_policy_name_svm',
            mock.Mock(return_value=policy_name))

        self.dm_session.create_snapmirror_svm(self.fake_src_share_server,
                                              self.fake_dest_share_server)

        self.dm_session.get_client_and_vserver_name.assert_called_once_with(
            self.fake_dest_share_server
        )
        self.dm_session.get_vserver_from_share_server.assert_called_once_with(
            self.fake_src_share_server
        )
        get_snapmirro_policy_name.assert_called_once_with(
            self.fake_dest_share_server['id'], self.dest_backend_name
        )
        mock_dest_client.create_snapmirror_policy.assert_called_once_with(
            policy_name
        )
        mock_dest_client.create_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver,
            policy=policy_name, schedule='hourly'
        )
        mock_dest_client.initialize_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver
        )

    def test_delete_snapmirror(self):
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=[mock_dest_client,
                                                mock_src_client]))
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_release_timeout = 30
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))
        mock_wait_for_snapmirror_delete = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_delete')
        mock_wait_for_snapmirror_release_vol = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_release_vol')

        self.dm_session.delete_snapmirror(self.fake_src_share,
                                          self.fake_dest_share)

        mock_dest_client.abort_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name, clear_checkpoint=False
        )
        mock_dest_client.delete_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name
        )
        mock_wait_for_snapmirror_delete.assert_called_once_with(
            mock_dest_client, self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name, timeout=30
        )
        mock_wait_for_snapmirror_release_vol.assert_called_once_with(
            self.source_vserver, self.dest_vserver, self.fake_src_vol_name,
            self.fake_dest_vol_name, False, mock_src_client,
            timeout=30
        )

    @ddt.data(True, False)
    def test_delete_snapmirror_svm(self, call_release):
        self.mock_object(self.dm_session, 'wait_for_snapmirror_release_svm')
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_release_timeout = 30
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))

        self.dm_session.delete_snapmirror_svm(self.fake_src_share_server,
                                              self.fake_dest_share_server,
                                              release=call_release)

        self.mock_dest_client.abort_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver
        )
        self.mock_dest_client.delete_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver
        )
        if call_release:
            release_mock = self.dm_session.wait_for_snapmirror_release_svm
            release_mock.assert_called_once_with(
                self.source_vserver, self.dest_vserver, self.mock_src_client,
                timeout=mock_backend_config.netapp_snapmirror_release_timeout
            )

    def test_delete_snapmirror_does_not_exist(self):
        """Ensure delete succeeds when the snapmirror does not exist."""
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        mock_dest_client.abort_snapmirror_vol.side_effect = (
            netapp_api.NaApiError(code=netapp_api.EAPIERROR))
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=[mock_dest_client,
                                                mock_src_client]))
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_release_timeout = 30
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))
        mock_wait_for_snapmirror_delete = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_delete')
        mock_wait_for_snapmirror_release_vol = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_release_vol')

        self.dm_session.delete_snapmirror(self.fake_src_share,
                                          self.fake_dest_share)

        mock_dest_client.abort_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name, clear_checkpoint=False
        )
        mock_dest_client.delete_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name
        )
        mock_wait_for_snapmirror_delete.assert_called_once_with(
            mock_dest_client, self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name, timeout=30
        )
        mock_wait_for_snapmirror_release_vol.assert_called_once_with(
            self.source_vserver, self.dest_vserver, self.fake_src_vol_name,
            self.fake_dest_vol_name, False, mock_src_client,
            timeout=30
        )

    def test_delete_snapmirror_svm_does_not_exist(self):
        """Ensure delete succeeds when the snapmirror does not exist."""
        self.mock_dest_client.abort_snapmirror_svm.side_effect = (
            netapp_api.NaApiError(code=netapp_api.EAPIERROR))
        self.mock_object(self.dm_session, 'wait_for_snapmirror_release_svm')
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_release_timeout = 30
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))

        self.dm_session.delete_snapmirror_svm(self.fake_src_share_server,
                                              self.fake_dest_share_server)

        self.mock_dest_client.abort_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver
        )
        self.mock_dest_client.delete_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver
        )
        release_mock = self.dm_session.wait_for_snapmirror_release_svm
        release_mock.assert_called_once_with(
            self.source_vserver, self.dest_vserver, self.mock_src_client,
            timeout=mock_backend_config.netapp_snapmirror_release_timeout
        )

    def test_delete_snapmirror_error_deleting(self):
        """Ensure delete succeeds when the snapmirror does not exist."""
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        mock_dest_client.delete_snapmirror_vol.side_effect = (
            netapp_api.NaApiError(code=netapp_api.ESOURCE_IS_DIFFERENT))
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=[mock_dest_client,
                                                mock_src_client]))
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_release_timeout = 30
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))
        mock_wait_for_snapmirror_release_vol = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_release_vol')

        self.dm_session.delete_snapmirror(self.fake_src_share,
                                          self.fake_dest_share)

        mock_dest_client.abort_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name, clear_checkpoint=False
        )
        mock_dest_client.delete_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name
        )
        mock_wait_for_snapmirror_release_vol.assert_called_once_with(
            self.source_vserver, self.dest_vserver, self.fake_src_vol_name,
            self.fake_dest_vol_name, False, mock_src_client,
            timeout=30
        )

    def test_delete_snapmirror_sync_policy(self):
        """Sync policy: no abort, wait for quiesced/delete, out_of_sync src."""
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=[mock_dest_client,
                                                mock_src_client]))
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_release_timeout = 30
        mock_backend_config.netapp_snapmirror_quiesce_timeout = 30
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))
        mock_wait_quiesced = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_quiesced')
        mock_wait_src_oos = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_out_of_sync_then_release')
        mock_wait_delete = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_delete')
        mock_wait_release = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_release_vol')

        self.fake_dest_share['metadata'] = {
            'replication_policy': 'StrictSync'}

        self.dm_session.delete_snapmirror(self.fake_src_share,
                                          self.fake_dest_share)

        mock_dest_client.abort_snapmirror_vol.assert_not_called()
        mock_dest_client.quiesce_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name
        )
        mock_wait_quiesced.assert_called_once_with(
            mock_dest_client, mock.ANY, self.fake_src_vol_name,
            mock.ANY, self.fake_dest_vol_name,
            timeout=30
        )
        mock_dest_client.delete_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name
        )
        mock_wait_delete.assert_called_once_with(
            mock_dest_client, mock.ANY, self.fake_src_vol_name,
            mock.ANY, self.fake_dest_vol_name,
            timeout=30
        )
        mock_wait_src_oos.assert_called_once_with(
            self.source_vserver, self.dest_vserver, self.fake_src_vol_name,
            self.fake_dest_vol_name, False, mock_src_client,
            timeout=30
        )
        mock_wait_release.assert_not_called()

    def test_delete_snapmirror_sync_policy_quiesce_fails(self):
        """Sync: a real quiesce failure aborts teardown and re-raises."""
        mock_dest_client = mock.Mock()
        mock_dest_client.quiesce_snapmirror_vol.side_effect = (
            netapp_api.NaApiError(code=netapp_api.EAPINOTFOUND))
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=[mock_dest_client]))
        mock_wait_quiesced = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_quiesced')

        self.fake_dest_share['metadata'] = {
            'replication_policy': 'StrictSync'}

        self.assertRaises(
            netapp_api.NaApiError,
            self.dm_session.delete_snapmirror,
            self.fake_src_share, self.fake_dest_share)

        # downstream steps must not run on a failed quiesce
        mock_wait_quiesced.assert_not_called()
        mock_dest_client.delete_snapmirror_vol.assert_not_called()
        # never abort for sync policies
        mock_dest_client.abort_snapmirror_vol.assert_not_called()

    def test_wait_for_snapmirror_quiesced(self):
        """Returns once the dest entry reports a quiesced status."""
        mock_dest_client = mock.Mock()
        mock_dest_client.get_snapmirrors.return_value = [
            {'relationship-status': 'quiesced',
             'mirror-state': 'snapmirrored'}]

        self.dm_session.wait_for_snapmirror_quiesced(
            mock_dest_client, self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name, timeout=30)

        mock_dest_client.get_snapmirrors.assert_called_once_with(
            source_vserver=self.source_vserver, dest_vserver=self.dest_vserver,
            source_volume=self.fake_src_vol_name,
            dest_volume=self.fake_dest_vol_name,
            desired_attributes=['relationship-status', 'mirror-state'])

    def test_wait_for_snapmirror_quiesced_already_gone(self):
        """Returns immediately when no dest entry exists."""
        mock_dest_client = mock.Mock()
        mock_dest_client.get_snapmirrors.return_value = []

        self.dm_session.wait_for_snapmirror_quiesced(
            mock_dest_client, self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name, timeout=30)

        mock_dest_client.get_snapmirrors.assert_called_once()

    def test_wait_for_snapmirror_quiesced_timeout_no_abort(self):
        """Raises on timeout but never aborts if the entry stays unquiesced."""
        mock_dest_client = mock.Mock()
        mock_dest_client.get_snapmirrors.return_value = [
            {'relationship-status': 'transferring',
             'mirror-state': 'snapmirrored'}]
        # timeout=5 with interval=5 => a single attempt, no real sleeping.

        self.assertRaises(
            exception.NetAppException,
            self.dm_session.wait_for_snapmirror_quiesced,
            mock_dest_client, self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name, timeout=5)

        # critically, the sync path must not abort on timeout
        mock_dest_client.abort_snapmirror_vol.assert_not_called()

    def test_delete_snapmirror_svm_error_deleting(self):
        """Ensure delete succeeds when the snapmirror does not exist."""
        self.mock_dest_client.delete_snapmirror_svm.side_effect = (
            netapp_api.NaApiError(code=netapp_api.ESOURCE_IS_DIFFERENT))
        self.mock_object(self.dm_session, 'wait_for_snapmirror_release_svm')
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_release_timeout = 30
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))

        self.dm_session.delete_snapmirror_svm(self.fake_src_share_server,
                                              self.fake_dest_share_server)

        self.mock_dest_client.abort_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver
        )
        self.mock_dest_client.delete_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver
        )
        release_mock = self.dm_session.wait_for_snapmirror_release_svm
        release_mock.assert_called_once_with(
            self.source_vserver, self.dest_vserver, self.mock_src_client,
            timeout=mock_backend_config.netapp_snapmirror_release_timeout
        )

    def test_delete_snapmirror_without_release(self):
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=[mock_dest_client,
                                                mock_src_client]))
        mock_wait_for_snapmirror_delete = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_delete')
        mock_wait_for_snapmirror_release_vol = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_release_vol')

        self.dm_session.delete_snapmirror(self.fake_src_share,
                                          self.fake_dest_share,
                                          release=False)

        mock_dest_client.abort_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name, clear_checkpoint=False
        )
        mock_dest_client.delete_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name
        )
        mock_wait_for_snapmirror_delete.assert_called_once_with(
            mock_dest_client, self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name,
            timeout=CONF[self.source_backend].netapp_snapmirror_release_timeout
        )
        self.assertFalse(mock_wait_for_snapmirror_release_vol.called)

    def test_delete_snapmirror_source_unreachable(self):
        mock_dest_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=[mock_dest_client,
                                                Exception]))
        mock_wait_for_snapmirror_delete = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_delete')
        mock_wait_for_snapmirror_release_vol = self.mock_object(
            self.dm_session, 'wait_for_snapmirror_release_vol')

        self.dm_session.delete_snapmirror(self.fake_src_share,
                                          self.fake_dest_share)

        mock_dest_client.abort_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name, clear_checkpoint=False
        )
        mock_dest_client.delete_snapmirror_vol.assert_called_once_with(
            mock.ANY, self.fake_src_vol_name, mock.ANY,
            self.fake_dest_vol_name
        )
        mock_wait_for_snapmirror_delete.assert_called_once_with(
            mock_dest_client, self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name,
            timeout=CONF[self.source_backend].netapp_snapmirror_release_timeout
        )
        self.assertFalse(mock_wait_for_snapmirror_release_vol.called)

    def test_break_snapmirror(self):
        self.mock_object(self.dm_session, 'quiesce_then_abort')
        self.mock_dest_client.get_volume.return_value = {'type': 'rw'}

        self.dm_session.break_snapmirror(self.fake_src_share,
                                         self.fake_dest_share)

        self.mock_dest_client.break_snapmirror_vol.assert_called_once_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name)

        self.dm_session.quiesce_then_abort.assert_called_once_with(
            self.fake_src_share, self.fake_dest_share,
            quiesce_wait_time=None)

        self.mock_dest_client.get_volume.assert_called_once_with(
            self.fake_dest_vol_name)

        self.mock_dest_client.mount_volume.assert_called_once_with(
            self.fake_dest_vol_name)

    def test_break_snapmirror_no_mount(self):
        self.mock_object(self.dm_session, 'quiesce_then_abort')
        self.mock_dest_client.get_volume.return_value = {'type': 'rw'}

        self.dm_session.break_snapmirror(self.fake_src_share,
                                         self.fake_dest_share,
                                         mount=False)

        self.mock_dest_client.break_snapmirror_vol.assert_called_once_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name)

        self.dm_session.quiesce_then_abort.assert_called_once_with(
            self.fake_src_share, self.fake_dest_share,
            quiesce_wait_time=None)

        self.mock_dest_client.get_volume.assert_called_once_with(
            self.fake_dest_vol_name)

        self.assertFalse(self.mock_dest_client.mount_volume.called)

    def test_break_snapmirror_wait_for_quiesced(self):
        self.mock_object(self.dm_session, 'quiesce_then_abort')
        self.mock_dest_client.get_volume.return_value = {'type': 'rw'}

        self.dm_session.break_snapmirror(self.fake_src_share,
                                         self.fake_dest_share)

        self.dm_session.quiesce_then_abort.assert_called_once_with(
            self.fake_src_share, self.fake_dest_share,
            quiesce_wait_time=None)

        self.mock_dest_client.break_snapmirror_vol.assert_called_once_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name)

        self.mock_dest_client.get_volume.assert_called_once_with(
            self.fake_dest_vol_name)

        self.mock_dest_client.mount_volume.assert_called_once_with(
            self.fake_dest_vol_name)

    def test_break_snapmirror_wait_for_rw(self):
        self.mock_object(self.dm_session, 'quiesce_then_abort')
        self.mock_object(time, 'sleep')
        # First call returns DP, second call returns RW
        self.mock_dest_client.get_volume.side_effect = [
            {'type': 'dp'},
            {'type': 'rw'},
        ]
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_quiesce_timeout = 10
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))

        self.dm_session.break_snapmirror(self.fake_src_share,
                                         self.fake_dest_share)

        self.dm_session.quiesce_then_abort.assert_called_once_with(
            self.fake_src_share, self.fake_dest_share,
            quiesce_wait_time=None)

        self.mock_dest_client.break_snapmirror_vol.assert_called_once_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name)

        # Should be called twice - first returns dp, second returns rw
        self.assertEqual(2, self.mock_dest_client.get_volume.call_count)
        time.sleep.assert_called_with(5)

        self.mock_dest_client.mount_volume.assert_called_once_with(
            self.fake_dest_vol_name)

    def test_break_snapmirror_timeout_waiting_for_rw(self):
        self.mock_object(self.dm_session, 'quiesce_then_abort')
        self.mock_object(time, 'sleep')
        # Always return DP - never becomes RW
        self.mock_dest_client.get_volume.return_value = {'type': 'dp'}
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_quiesce_timeout = 10
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))

        self.assertRaises(exception.NetAppException,
                          self.dm_session.break_snapmirror,
                          self.fake_src_share,
                          self.fake_dest_share)

        self.dm_session.quiesce_then_abort.assert_called_once_with(
            self.fake_src_share, self.fake_dest_share,
            quiesce_wait_time=None)

        self.mock_dest_client.break_snapmirror_vol.assert_called_once_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name)

        # Should retry based on timeout/interval (10s / 5s = 2 total attempts)
        self.assertEqual(2, self.mock_dest_client.get_volume.call_count)

        # Should NOT mount if volume never became RW
        self.assertFalse(self.mock_dest_client.mount_volume.called)

    @ddt.data(None, 2, 30)
    def test_quiesce_then_abort_wait_time(self, wait_time):
        self.mock_object(time, 'sleep')
        mock_get_snapmirrors = mock.Mock(
            return_value=[{'relationship-status': "transferring"}])
        self.mock_object(self.mock_dest_client, 'get_snapmirrors',
                         mock_get_snapmirrors)
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_quiesce_timeout = 10
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))

        self.dm_session.quiesce_then_abort(self.fake_src_share,
                                           self.fake_dest_share,
                                           quiesce_wait_time=wait_time)

        self.mock_dest_client.get_snapmirrors.assert_called_with(
            source_vserver=self.source_vserver,
            dest_vserver=self.dest_vserver,
            source_volume=self.fake_src_vol_name,
            dest_volume=self.fake_dest_vol_name,
            desired_attributes=['relationship-status', 'mirror-state']
        )

        call_count = self.mock_dest_client.get_snapmirrors.call_count
        if wait_time:
            if wait_time > 5:
                self.assertEqual(wait_time / 5, call_count)
            else:
                self.assertEqual(1, call_count)
        else:
            self.assertEqual(2, call_count)

    def test_quiesce_then_abort_timeout(self):
        self.mock_object(time, 'sleep')
        mock_get_snapmirrors = mock.Mock(
            return_value=[{'relationship-status': "transferring"}])
        self.mock_object(self.mock_dest_client, 'get_snapmirrors',
                         mock_get_snapmirrors)
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_quiesce_timeout = 10
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))

        self.dm_session.quiesce_then_abort(self.fake_src_share,
                                           self.fake_dest_share)

        self.mock_dest_client.get_snapmirrors.assert_called_with(
            source_vserver=self.source_vserver,
            dest_vserver=self.dest_vserver,
            source_volume=self.fake_src_vol_name,
            dest_volume=self.fake_dest_vol_name,
            desired_attributes=['relationship-status', 'mirror-state']
        )
        self.assertEqual(2, self.mock_dest_client.get_snapmirrors.call_count)

        self.mock_dest_client.quiesce_snapmirror_vol.assert_called_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name)

        self.mock_dest_client.abort_snapmirror_vol.assert_called_once_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name,
            clear_checkpoint=False
        )

    def test_quiesce_then_abort_svm_timeout(self):
        self.mock_object(time, 'sleep')
        mock_get_snapmirrors = mock.Mock(
            return_value=[{'relationship-status': "transferring"}])
        self.mock_object(self.mock_dest_client, 'get_snapmirrors_svm',
                         mock_get_snapmirrors)
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_snapmirror_quiesce_timeout = 10
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))

        self.dm_session.quiesce_then_abort_svm(self.fake_src_share_server,
                                               self.fake_dest_share_server)

        self.mock_dest_client.get_snapmirrors_svm.assert_called_with(
            source_vserver=self.source_vserver,
            dest_vserver=self.dest_vserver,
            desired_attributes=['relationship-status', 'mirror-state']
        )
        self.assertEqual(2,
                         self.mock_dest_client.get_snapmirrors_svm.call_count)

        self.mock_dest_client.quiesce_snapmirror_svm.assert_called_with(
            self.source_vserver, self.dest_vserver)

        self.mock_dest_client.abort_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver,
            clear_checkpoint=False
        )

    def test_quiesce_then_abort_wait_for_quiesced(self):
        self.mock_object(time, 'sleep')
        self.mock_object(self.mock_dest_client, 'get_snapmirrors',
                         mock.Mock(side_effect=[
                             [{'relationship-status': "transferring"}],
                             [{'relationship-status': "quiesced"}]]))

        self.dm_session.quiesce_then_abort(self.fake_src_share,
                                           self.fake_dest_share)

        self.mock_dest_client.get_snapmirrors.assert_called_with(
            source_vserver=self.source_vserver,
            dest_vserver=self.dest_vserver,
            source_volume=self.fake_src_vol_name,
            dest_volume=self.fake_dest_vol_name,
            desired_attributes=['relationship-status', 'mirror-state']
        )
        self.assertEqual(2, self.mock_dest_client.get_snapmirrors.call_count)

        self.mock_dest_client.quiesce_snapmirror_vol.assert_called_once_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name)

    def test_quiesce_then_abort_svm_wait_for_quiesced(self):
        self.mock_object(time, 'sleep')
        self.mock_object(self.mock_dest_client, 'get_snapmirrors_svm',
                         mock.Mock(side_effect=[
                             [{'relationship-status': "transferring"}],
                             [{'relationship-status': "quiesced"}]]))

        self.dm_session.quiesce_then_abort_svm(self.fake_src_share_server,
                                               self.fake_dest_share_server)

        self.mock_dest_client.get_snapmirrors_svm.assert_called_with(
            source_vserver=self.source_vserver,
            dest_vserver=self.dest_vserver,
            desired_attributes=['relationship-status', 'mirror-state']
        )
        self.assertEqual(2,
                         self.mock_dest_client.get_snapmirrors_svm.call_count)

        self.mock_dest_client.quiesce_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver)

    def test_resync_snapmirror(self):
        self.dm_session.resync_snapmirror(self.fake_src_share,
                                          self.fake_dest_share)

        self.mock_dest_client.resync_snapmirror_vol.assert_called_once_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name)

    def test_change_snapmirror_source(self):
        fake_new_src_share = copy.deepcopy(fake.SHARE)
        fake_new_src_share['id'] = 'd02d497a-236c-4852-812a-0d39373e312a'
        fake_new_src_share_name = 'share_d02d497a_236c_4852_812a_0d39373e312a'
        mock_new_src_client = mock.Mock()
        self.mock_object(self.dm_session, 'delete_snapmirror')
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=[self.mock_dest_client,
                                                self.mock_src_client,
                                                self.mock_dest_client,
                                                mock_new_src_client]))
        self.mock_object(na_utils, 'get_relationship_type',
                         mock.Mock(return_value=na_utils.DATA_PROTECTION_TYPE))

        self.dm_session.change_snapmirror_source(
            self.fake_dest_share, self.fake_src_share, fake_new_src_share,
            [self.fake_dest_share, self.fake_src_share, fake_new_src_share])

        self.assertFalse(self.mock_src_client.release_snapmirror_vol.called)

        self.assertEqual(4, self.dm_session.delete_snapmirror.call_count)
        self.dm_session.delete_snapmirror.assert_called_with(
            mock.ANY, mock.ANY, release=True, relationship_info_only=True
        )

        self.mock_dest_client.create_snapmirror_vol.assert_called_once_with(
            mock.ANY, fake_new_src_share_name, mock.ANY,
            self.fake_dest_vol_name, na_utils.EXTENDED_DATA_PROTECTION_TYPE,
            schedule='hourly',
            policy=na_utils.MIRROR_ALL_SNAP_POLICY
        )

        self.mock_dest_client.resync_snapmirror_vol.assert_called_once_with(
            mock.ANY, fake_new_src_share_name, mock.ANY,
            self.fake_dest_vol_name
        )

    def test_change_snapmirror_source_dhss_true(self):
        fake_new_src_share = copy.deepcopy(self.fake_src_share)
        fake_new_src_share['id'] = 'd02d497a-236c-4852-812a-0d39373e312a'
        fake_new_src_share_name = 'share_d02d497a_236c_4852_812a_0d39373e312a'
        fake_new_src_share_server = fake_new_src_share['share_server']
        fake_new_src_ss_name = (
            fake_new_src_share_server['backend_details']['vserver_name'])
        self.mock_object(self.dm_session, 'delete_snapmirror')
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=[self.mock_dest_client,
                                                self.mock_src_client]))
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.driver_handles_share_servers = True
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))
        self.mock_object(self.mock_dest_client, 'get_vserver_peers',
                         mock.Mock(return_value=[]))
        peer_cluster_name = 'new_src_cluster_name'
        self.mock_object(self.mock_src_client, 'get_cluster_name',
                         mock.Mock(return_value=peer_cluster_name))
        self.mock_object(na_utils, 'get_relationship_type',
                         mock.Mock(return_value=na_utils.DATA_PROTECTION_TYPE))

        self.dm_session.change_snapmirror_source(
            self.fake_dest_share, self.fake_src_share, fake_new_src_share,
            [self.fake_dest_share, self.fake_src_share, fake_new_src_share])

        self.assertEqual(4, self.dm_session.delete_snapmirror.call_count)

        self.mock_dest_client.get_vserver_peers.assert_called_once_with(
            self.dest_vserver, fake_new_src_ss_name
        )
        self.assertTrue(self.mock_src_client.get_cluster_name.called)
        self.mock_dest_client.create_vserver_peer.assert_called_once_with(
            self.dest_vserver, fake_new_src_ss_name,
            peer_cluster_name=peer_cluster_name
        )
        self.mock_src_client.accept_vserver_peer.assert_called_once_with(
            fake_new_src_ss_name, self.dest_vserver
        )
        self.dm_session.delete_snapmirror.assert_called_with(
            mock.ANY, mock.ANY, release=True, relationship_info_only=True
        )
        self.mock_dest_client.create_snapmirror_vol.assert_called_once_with(
            mock.ANY, fake_new_src_share_name, mock.ANY,
            self.fake_dest_vol_name,
            na_utils.EXTENDED_DATA_PROTECTION_TYPE,
            schedule='hourly',
            policy=na_utils.MIRROR_ALL_SNAP_POLICY
        )
        self.mock_dest_client.resync_snapmirror_vol.assert_called_once_with(
            mock.ANY, fake_new_src_share_name, mock.ANY,
            self.fake_dest_vol_name
        )

    def test_get_snapmirrors(self):
        self.mock_object(self.mock_dest_client, 'get_snapmirrors')

        self.dm_session.get_snapmirrors(self.fake_src_share,
                                        self.fake_dest_share)

        self.mock_dest_client.get_snapmirrors.assert_called_with(
            source_vserver=self.source_vserver,
            dest_vserver=self.dest_vserver,
            source_volume=self.fake_src_vol_name,
            dest_volume=self.fake_dest_vol_name,
            desired_attributes=['relationship-status',
                                'policy',
                                'policy-type',
                                'mirror-state',
                                'schedule',
                                'source-vserver',
                                'source-volume',
                                'last-transfer-end-timestamp',
                                'last-transfer-size',
                                'last-transfer-error']
        )
        self.assertEqual(1, self.mock_dest_client.get_snapmirrors.call_count)

    def test_get_snapmirrors_svm(self):
        mock_dest_client = mock.Mock()
        self.mock_object(self.dm_session, 'get_client_and_vserver_name',
                         mock.Mock(return_value=(mock_dest_client,
                                                 self.dest_vserver)))
        self.mock_object(mock_dest_client, 'get_snapmirrors_svm')

        self.dm_session.get_snapmirrors_svm(self.fake_src_share_server,
                                            self.fake_dest_share_server)

        mock_dest_client.get_snapmirrors_svm.assert_called_with(
            source_vserver=self.source_vserver,
            dest_vserver=self.dest_vserver,
            desired_attributes=['relationship-status',
                                'mirror-state',
                                'last-transfer-end-timestamp']
        )
        self.assertEqual(1, mock_dest_client.get_snapmirrors_svm.call_count)

    def test_get_snapmirror_destinations_svm(self):
        mock_dest_client = mock.Mock()
        self.mock_object(self.dm_session, 'get_client_and_vserver_name',
                         mock.Mock(return_value=(mock_dest_client,
                                                 self.dest_vserver)))
        self.mock_object(mock_dest_client, 'get_snapmirror_destinations_svm')

        self.dm_session.get_snapmirror_destinations_svm(
            self.fake_src_share_server, self.fake_dest_share_server)

        mock_dest_client.get_snapmirror_destinations_svm.assert_called_with(
            source_vserver=self.source_vserver,
            dest_vserver=self.dest_vserver,
        )
        self.assertEqual(1, mock_dest_client.get_snapmirror_destinations_svm
                         .call_count)

    def test_update_snapmirror(self):
        self.mock_object(self.mock_dest_client, 'get_snapmirrors')

        self.dm_session.update_snapmirror(self.fake_src_share,
                                          self.fake_dest_share)

        self.mock_dest_client.update_snapmirror_vol.assert_called_once_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name)

    def test_update_snapmirror_svm(self):
        mock_dest_client = mock.Mock()
        self.mock_object(self.dm_session, 'get_client_and_vserver_name',
                         mock.Mock(return_value=(mock_dest_client,
                                                 self.dest_vserver)))

        self.dm_session.update_snapmirror_svm(self.fake_src_share_server,
                                              self.fake_dest_share_server)

        mock_dest_client.update_snapmirror_svm.assert_called_once_with(
            self.source_vserver, self.dest_vserver)

    def test_abort_and_break_snapmirror_svm(self):
        mock_dest_client = mock.Mock()
        self.mock_object(self.dm_session, 'get_client_and_vserver_name',
                         mock.Mock(return_value=(mock_dest_client,
                                                 self.dest_vserver)))
        self.mock_object(self.dm_session, 'quiesce_then_abort_svm')

        self.dm_session.quiesce_and_break_snapmirror_svm(
            self.fake_src_share_server, self.fake_dest_share_server
        )

        self.dm_session.get_client_and_vserver_name.assert_called_once_with(
            self.fake_dest_share_server
        )
        self.dm_session.quiesce_then_abort_svm.assert_called_once_with(
            self.fake_src_share_server, self.fake_dest_share_server
        )
        mock_dest_client.break_snapmirror_svm(self.source_vserver,
                                              self.dest_vserver)

    @ddt.data({'snapmirrors': ['fake_snapmirror'],
               'vserver_subtype': 'default'},
              {'snapmirrors': [],
               'vserver_subtype': 'default'},
              {'snapmirrors': [],
               'vserver_subtype': 'dp_destination'})
    @ddt.unpack
    def test_cancel_snapmirror_svm(self, snapmirrors, vserver_subtype):
        mock_dest_client = mock.Mock()
        self.mock_object(self.dm_session, 'get_client_and_vserver_name',
                         mock.Mock(return_value=(mock_dest_client,
                                                 self.dest_vserver)))
        mock_backend_config = na_fakes.create_configuration()
        mock_backend_config.netapp_server_migration_state_change_timeout = 30
        self.mock_object(data_motion, 'get_backend_configuration',
                         mock.Mock(return_value=mock_backend_config))
        self.mock_object(self.dm_session, 'get_snapmirrors_svm',
                         mock.Mock(return_value=snapmirrors))
        self.mock_object(self.dm_session, 'quiesce_and_break_snapmirror_svm')
        self.mock_object(self.dm_session, 'wait_for_vserver_state')
        self.mock_object(self.dm_session, 'delete_snapmirror_svm')
        vserver_info = copy.deepcopy(fake.VSERVER_INFO)
        vserver_info['subtype'] = vserver_subtype
        self.mock_object(mock_dest_client, 'get_vserver_info',
                         mock.Mock(return_value=vserver_info))
        self.mock_object(self.dm_session, 'convert_svm_to_default_subtype')

        self.dm_session.cancel_snapmirror_svm(self.fake_src_share_server,
                                              self.fake_dest_share_server)

        data_motion.get_backend_configuration.assert_called_once_with(
            self.dest_backend_name
        )
        self.dm_session.get_client_and_vserver_name.assert_called_once_with(
            self.fake_dest_share_server
        )
        self.dm_session.get_snapmirrors_svm.assert_called_once_with(
            self.fake_src_share_server, self.fake_dest_share_server
        )
        if snapmirrors:
            quiesce_mock = self.dm_session.quiesce_and_break_snapmirror_svm
            quiesce_mock.assert_called_once_with(
                self.fake_src_share_server, self.fake_dest_share_server
            )
            self.dm_session.wait_for_vserver_state.assert_called_once_with(
                self.dest_vserver, mock_dest_client, subtype='default',
                state='running', operational_state='stopped',
                timeout=(mock_backend_config
                         .netapp_server_migration_state_change_timeout)
            )
            self.dm_session.delete_snapmirror_svm.assert_called_once_with(
                self.fake_src_share_server, self.fake_dest_share_server
            )
        else:
            mock_dest_client.get_vserver_info.assert_called_once_with(
                self.dest_vserver
            )
            convert_svm = self.dm_session.convert_svm_to_default_subtype
            if vserver_subtype == 'dp_destination':
                convert_svm.assert_called_once_with(
                    self.dest_vserver, mock_dest_client,
                    timeout=(mock_backend_config
                             .netapp_server_migration_state_change_timeout)
                )
            else:
                self.assertFalse(convert_svm.called)

    def test_resume_snapmirror(self):
        self.mock_object(self.mock_dest_client, 'get_snapmirrors')

        self.dm_session.resume_snapmirror(self.fake_src_share,
                                          self.fake_dest_share)

        self.mock_dest_client.resume_snapmirror_vol.assert_called_once_with(
            self.source_vserver, self.fake_src_vol_name,
            self.dest_vserver, self.fake_dest_vol_name)

    @ddt.data((None, exception.StorageCommunicationException),
              (exception.StorageCommunicationException, None))
    @ddt.unpack
    def test_remove_qos_on_old_active_replica_unreachable_backend(self,
                                                                  side_eff_1,
                                                                  side_eff_2):
        mock_source_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=mock_source_client))
        self.mock_object(
            mock_source_client, 'set_qos_policy_group_for_volume',
            mock.Mock(side_effect=side_eff_1))
        self.mock_object(
            mock_source_client, 'mark_qos_policy_group_for_deletion',
            mock.Mock(side_effect=side_eff_2))
        self.mock_object(data_motion.LOG, 'exception')

        retval = self.dm_session.remove_qos_on_old_active_replica(
            self.fake_src_share, None)

        self.assertIsNone(retval)
        (mock_source_client.set_qos_policy_group_for_volume
         .assert_called_once_with(self.fake_src_vol_name, 'none'))
        data_motion.LOG.exception.assert_called_once()

    def test_remove_qos_on_old_active_replica(self):
        mock_source_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=mock_source_client))
        self.mock_object(data_motion.LOG, 'exception')

        retval = self.dm_session.remove_qos_on_old_active_replica(
            self.fake_src_share, None)

        self.assertIsNone(retval)
        (mock_source_client.set_qos_policy_group_for_volume
         .assert_called_once_with(self.fake_src_vol_name, 'none'))
        data_motion.LOG.exception.assert_not_called()

    def test_remove_qos_on_old_active_replica_qos_type_specs(self):
        mock_source_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=mock_source_client))
        self.mock_object(data_motion.LOG, 'exception')

        qos_type_specs = {
            'policy_type': 'adaptive',
            'peak-iops': '5000',
            'expected-iops': '3000',
        }

        retval = self.dm_session.remove_qos_on_old_active_replica(
            self.fake_src_share, qos_type_specs)

        self.assertIsNone(retval)
        (mock_source_client.set_qos_adaptive_policy_group_for_volume
         .assert_called_once_with(self.fake_src_vol_name, 'none'))
        data_motion.LOG.exception.assert_not_called()

    @ddt.data(True, False)
    def test_convert_svm_to_default_subtype(self, is_dest):
        mock_client = mock.Mock()
        vserver_info_default = copy.deepcopy(fake.VSERVER_INFO)
        vserver_info_default['subtype'] = 'default'
        vserver_info_dp = copy.deepcopy(fake.VSERVER_INFO)
        vserver_info_dp['subtype'] = 'dp_destination'
        self.mock_object(mock_client, 'get_vserver_info',
                         mock.Mock(side_effect=[vserver_info_dp,
                                                vserver_info_default]))
        self.mock_object(mock_client, 'break_snapmirror_svm')

        self.dm_session.convert_svm_to_default_subtype(fake.VSERVER1,
                                                       mock_client,
                                                       is_dest_path=is_dest,
                                                       timeout=20)

        mock_client.get_vserver_info.assert_has_calls([
            mock.call(fake.VSERVER1), mock.call(fake.VSERVER1)])
        if is_dest:
            mock_client.break_snapmirror_svm.assert_called_once_with(
                dest_vserver=fake.VSERVER1
            )
        else:
            mock_client.break_snapmirror_svm.assert_called_once_with(
                source_vserver=fake.VSERVER1
            )

    def test_convert_svm_to_default_subtype_timeout(self):
        mock_client = mock.Mock()
        vserver_info_dp = copy.deepcopy(fake.VSERVER_INFO)
        vserver_info_dp['subtype'] = 'dp_destination'
        self.mock_object(mock_client, 'get_vserver_info',
                         mock.Mock(side_effect=[vserver_info_dp]))
        self.mock_object(mock_client, 'break_snapmirror_svm')

        self.assertRaises(
            exception.NetAppException,
            self.dm_session.convert_svm_to_default_subtype,
            fake.VSERVER1, mock_client, is_dest_path=True, timeout=10)

        mock_client.get_vserver_info.assert_called_once_with(fake.VSERVER1)
        mock_client.break_snapmirror_svm.assert_called_once_with(
            dest_vserver=fake.VSERVER1)

    def test_wait_for_vserver_state(self,):
        mock_client = mock.Mock()
        vserver_info_default = copy.deepcopy(fake.VSERVER_INFO)
        vserver_info_default['subtype'] = 'default'
        vserver_info_dp = copy.deepcopy(fake.VSERVER_INFO)
        vserver_info_dp['subtype'] = 'dp_destination'
        self.mock_object(mock_client, 'get_vserver_info',
                         mock.Mock(side_effect=[vserver_info_dp,
                                                vserver_info_default]))

        self.dm_session.wait_for_vserver_state(fake.VSERVER1, mock_client,
                                               state='running',
                                               operational_state='running',
                                               subtype='default', timeout=20)

        mock_client.get_vserver_info.assert_has_calls([
            mock.call(fake.VSERVER1), mock.call(fake.VSERVER1)])

    def test_wait_for_vserver_state_timeout(self):
        mock_client = mock.Mock()
        vserver_info_dp = copy.deepcopy(fake.VSERVER_INFO)
        vserver_info_dp['subtype'] = 'dp_destination'
        self.mock_object(mock_client, 'get_vserver_info',
                         mock.Mock(side_effect=[vserver_info_dp]))

        self.assertRaises(
            exception.NetAppException,
            self.dm_session.wait_for_vserver_state,
            fake.VSERVER1, mock_client, state='running',
            operational_state='running', subtype='default', timeout=10)

        mock_client.get_vserver_info.assert_called_once_with(fake.VSERVER1)

    @ddt.data(mock.Mock(),
              mock.Mock(side_effect=netapp_api.NaApiError(
                  code=netapp_api.EOBJECTNOTFOUND)))
    def test_wait_for_snapmirror_release_svm(self, release_snapmirror_ret):
        src_mock_client = mock.Mock()
        get_snapmirrors_mock = self.mock_object(
            src_mock_client, 'get_snapmirror_destinations_svm',
            mock.Mock(side_effect=[['fake_snapmirror'], []]))
        self.mock_object(src_mock_client, 'release_snapmirror_svm',
                         release_snapmirror_ret)

        self.dm_session.wait_for_snapmirror_release_svm(fake.VSERVER1,
                                                        fake.VSERVER2,
                                                        src_mock_client,
                                                        timeout=20)
        get_snapmirrors_mock.assert_has_calls([
            mock.call(source_vserver=fake.VSERVER1,
                      dest_vserver=fake.VSERVER2),
            mock.call(source_vserver=fake.VSERVER1,
                      dest_vserver=fake.VSERVER2)])
        src_mock_client.release_snapmirror_svm.assert_called_once_with(
            fake.VSERVER1, fake.VSERVER2)

    def test_wait_for_snapmirror_release_svm_timeout(self):
        src_mock_client = mock.Mock()
        get_snapmirrors_mock = self.mock_object(
            src_mock_client, 'get_snapmirror_destinations_svm',
            mock.Mock(side_effect=[['fake_snapmirror']]))
        self.mock_object(src_mock_client, 'release_snapmirror_svm')

        self.assertRaises(exception.NetAppException,
                          self.dm_session.wait_for_snapmirror_release_svm,
                          fake.VSERVER1, fake.VSERVER2,
                          src_mock_client, timeout=10)

        get_snapmirrors_mock.assert_called_once_with(
            source_vserver=fake.VSERVER1, dest_vserver=fake.VSERVER2)
        src_mock_client.release_snapmirror_svm.assert_called_once_with(
            fake.VSERVER1, fake.VSERVER2
        )

    def test_wait_for_mount_replica(self):

        mock_client = mock.Mock()
        mock_client.get_snapmirrors.return_value = []
        self.mock_object(time, 'sleep')
        mock_warning_log = self.mock_object(data_motion.LOG, 'warning')

        self.dm_session.wait_for_mount_replica(
            mock_client, fake.SHARE_NAME)

        mock_client.mount_volume.assert_called_once_with(fake.SHARE_NAME, None)
        self.assertEqual(0, mock_warning_log.call_count)

    def test_wait_for_mount_replica_timeout(self):

        mock_client = mock.Mock()
        mock_client.get_snapmirrors.return_value = []
        self.mock_object(time, 'sleep')
        mock_warning_log = self.mock_object(data_motion.LOG, 'warning')
        undergoing_snapmirror = (
            'The volume is undergoing a snapmirror initialize.')
        na_api_error = netapp_api.NaApiError(code=netapp_api.EAPIERROR,
                                             message=undergoing_snapmirror)
        mock_client.mount_volume.side_effect = na_api_error

        self.assertRaises(exception.NetAppException,
                          self.dm_session.wait_for_mount_replica,
                          mock_client, fake.SHARE_NAME, timeout=30)

        self.assertEqual(3, mock_client.mount_volume.call_count)
        self.assertEqual(3, mock_warning_log.call_count)

    def test_wait_for_mount_replica_api_not_found(self):

        mock_client = mock.Mock()
        mock_client.get_snapmirrors.return_value = []
        self.mock_object(time, 'sleep')
        mock_warning_log = self.mock_object(data_motion.LOG, 'warning')
        na_api_error = netapp_api.NaApiError(code=netapp_api.EOBJECTNOTFOUND)
        mock_client.mount_volume.side_effect = na_api_error

        self.assertRaises(exception.NetAppException,
                          self.dm_session.wait_for_mount_replica,
                          mock_client, fake.SHARE_NAME, timeout=30)

        mock_client.mount_volume.assert_called_once_with(fake.SHARE_NAME, None)
        mock_warning_log.assert_not_called()

    def test_wait_for_mount_replica_sync_in_sync_mounts_immediately(self):
        """Sync relationship reaching in_sync should mount on first try."""

        mock_client = mock.Mock()
        self.mock_object(time, 'sleep')
        mock_client.get_snapmirrors.return_value = [{
            'policy-type': 'strict_sync_mirror',
            'mirror-state': 'snapmirrored',
            'relationship-status': 'insync',
        }]

        self.dm_session.wait_for_mount_replica(
            mock_client, fake.SHARE_NAME)

        mock_client.mount_volume.assert_called_once_with(fake.SHARE_NAME, None)

    def test_wait_for_mount_replica_sync_terminal_fails_fast(self):
        """A broken/error Sync relationship must NOT spin retries."""

        mock_client = mock.Mock()
        self.mock_object(time, 'sleep')
        mock_client.get_snapmirrors.return_value = [{
            'policy-type': 'strict_sync_mirror',
            'mirror-state': 'broken-off',
            'relationship-status': 'broken-off',
            'last-transfer-error': (
                'is already the source of an existing SnapMirror '
                'Synchronous relationship. Fanout is not supported '
                'for SnapMirror Synchronous relationships.'),
        }]

        self.assertRaises(exception.NetAppException,
                          self.dm_session.wait_for_mount_replica,
                          mock_client, fake.SHARE_NAME, timeout=30)
        # Mount must NOT have been attempted — we failed fast on the
        # SnapMirror state instead of grinding through 3 retries.
        mock_client.mount_volume.assert_not_called()

    def test_wait_for_mount_replica_async_idle_mounts_immediately(self):
        """Async DP relationship in idle/snapmirrored should mount."""

        mock_client = mock.Mock()
        self.mock_object(time, 'sleep')
        mock_client.get_snapmirrors.return_value = [{
            'policy-type': 'async_mirror',
            'mirror-state': 'snapmirrored',
            'relationship-status': 'idle',
        }]

        self.dm_session.wait_for_mount_replica(
            mock_client, fake.SHARE_NAME)

        mock_client.mount_volume.assert_called_once_with(fake.SHARE_NAME, None)

    def test_wait_for_mount_replica_falls_back_when_sm_state_unknown(self):
        """Legacy substring match still works when SnapMirror lookup fails."""

        mock_client = mock.Mock()
        self.mock_object(time, 'sleep')
        mock_client.get_snapmirrors.side_effect = netapp_api.NaApiError(
            code=netapp_api.EAPIERROR)
        undergoing_snapmirror = (
            'The volume is undergoing a snapmirror initialize.')
        mock_client.mount_volume.side_effect = netapp_api.NaApiError(
            code=netapp_api.EAPIERROR, message=undergoing_snapmirror)

        self.assertRaises(exception.NetAppException,
                          self.dm_session.wait_for_mount_replica,
                          mock_client, fake.SHARE_NAME, timeout=30)
        # Fell back to the substring heuristic and retried.
        self.assertEqual(3, mock_client.mount_volume.call_count)

    def test_wait_for_mount_replica_custom_mount_point_name(self):

        mock_client = mock.Mock()
        mock_client.get_snapmirrors.return_value = []
        self.mock_object(time, 'sleep')

        self.dm_session.wait_for_mount_replica(
            mock_client, fake.SHARE_NAME,
            mount_point_name='my-custom-mount')

        mock_client.mount_volume.assert_called_once_with(
            fake.SHARE_NAME, '/my-custom-mount')

    @ddt.data(mock.Mock(),
              mock.Mock(side_effect=netapp_api.NaApiError(
                  code=netapp_api.EOBJECTNOTFOUND)))
    def test_wait_for_snapmirror_release_vol(self, release_snapmirror_ret):
        src_mock_client = mock.Mock()
        get_snapmirrors_mock = self.mock_object(
            src_mock_client, 'get_snapmirror_destinations',
            mock.Mock(side_effect=[['fake_snapmirror'], []]))
        self.mock_object(src_mock_client, 'release_snapmirror_vol',
                         release_snapmirror_ret)

        self.dm_session.wait_for_snapmirror_release_vol(fake.VSERVER1,
                                                        fake.VSERVER2,
                                                        fake.SHARE_NAME,
                                                        fake.SHARE_NAME2,
                                                        False,
                                                        src_mock_client,
                                                        timeout=20)
        get_snapmirrors_mock.assert_has_calls([
            mock.call(source_vserver=fake.VSERVER1,
                      dest_vserver=fake.VSERVER2,
                      source_volume=fake.SHARE_NAME,
                      dest_volume=fake.SHARE_NAME2),
            mock.call(source_vserver=fake.VSERVER1,
                      dest_vserver=fake.VSERVER2,
                      source_volume=fake.SHARE_NAME,
                      dest_volume=fake.SHARE_NAME2)])
        src_mock_client.release_snapmirror_vol.assert_called_once_with(
            fake.VSERVER1, fake.SHARE_NAME, fake.VSERVER2, fake.SHARE_NAME2,
            relationship_info_only=False)

    def test_wait_for_snapmirror_release_vol_timeout(self):
        src_mock_client = mock.Mock()
        get_snapmirrors_mock = self.mock_object(
            src_mock_client, 'get_snapmirror_destinations',
            mock.Mock(side_effect=[['fake_snapmirror']]))
        self.mock_object(src_mock_client, 'release_snapmirror_vol')

        self.assertRaises(exception.NetAppException,
                          self.dm_session.wait_for_snapmirror_release_vol,
                          fake.VSERVER1, fake.VSERVER2, fake.SHARE_NAME,
                          fake.SHARE_NAME2, False, src_mock_client,
                          timeout=10)

        get_snapmirrors_mock.assert_has_calls([
            mock.call(source_vserver=fake.VSERVER1,
                      dest_vserver=fake.VSERVER2,
                      source_volume=fake.SHARE_NAME,
                      dest_volume=fake.SHARE_NAME2)])
        src_mock_client.release_snapmirror_vol.assert_called_once_with(
            fake.VSERVER1, fake.SHARE_NAME, fake.VSERVER2, fake.SHARE_NAME2,
            relationship_info_only=False)

    @ddt.data([{'id': 'src_share'}, {'id': 'dst_share'}],
              [{'id': 'dst_share'}])
    def test_cleanup_previous_snapmirror_relationships(self, replica_list):
        mock_src_client = mock.Mock()
        src_backend_info = ('src_share', 'src_vserver', 'src_backend')
        dst_backend_info = ('dst_share', 'dst_vserver', 'dst_backend')
        self.mock_object(self.dm_session, 'get_backend_info_for_share',
                         mock.Mock(side_effect=[src_backend_info,
                                                dst_backend_info]))
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=mock_src_client))
        self.mock_object(mock_src_client, 'release_snapmirror_vol')

        result = self.dm_session.cleanup_previous_snapmirror_relationships(
            {'id': 'src_share'}, replica_list)

        data_motion.get_client_for_backend.assert_called_once_with(
            'src_backend', vserver_name='src_vserver')
        self.dm_session.get_backend_info_for_share.assert_has_calls([
            mock.call({'id': 'src_share'}),
            mock.call({'id': 'dst_share'})
        ])
        mock_src_client.release_snapmirror_vol.assert_called_once_with(
            'src_vserver', 'src_share', 'dst_vserver', 'dst_share')

        self.assertIsNone(result)

    @ddt.data(netapp_api.NaApiError(),
              netapp_api.NaApiError(code=netapp_api.EOBJECTNOTFOUND),
              netapp_api.NaApiError(code=netapp_api.ESOURCE_IS_DIFFERENT),
              netapp_api.NaApiError(code='some_random_code',
                                    message="(entry doesn't exist)"),
              netapp_api.NaApiError(code='some_random_code',
                                    message='(actually, entry does exist!)'))
    def test_cleanup_previous_snapmirror_relationships_does_not_exist(
            self, release_exception):
        mock_src_client = mock.Mock()
        self.mock_object(self.dm_session, 'get_backend_info_for_share',
                         mock.Mock(return_value=(
                             mock.Mock(), mock.Mock(), mock.Mock())))
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=mock_src_client))
        self.mock_object(mock_src_client, 'release_snapmirror_vol',
                         mock.Mock(side_effect=release_exception))

        replica = {'id': 'src_share'}
        replica_list = [replica, {'id': 'dst_share'}]

        result = self.dm_session.cleanup_previous_snapmirror_relationships(
            replica, replica_list)

        mock_src_client.release_snapmirror_vol.assert_called()
        self.assertIsNone(result)

    def test_has_leftover_source_snapmirrors_found(self):
        mock_src_client = mock.Mock()
        src_backend_info = ('src_share', 'src_vserver', 'src_backend')
        dst_backend_info = ('dst_share', 'dst_vserver', 'dst_backend')
        self.mock_object(self.dm_session, 'get_backend_info_for_share',
                         mock.Mock(side_effect=[src_backend_info,
                                                dst_backend_info]))
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=mock_src_client))
        self.mock_object(
            mock_src_client, 'get_snapmirror_destinations',
            mock.Mock(return_value=[{'destination-volume': 'dst_share'}]))

        replica = {'id': 'src_share'}
        replica_list = [replica, {'id': 'dst_share'}]

        result = self.dm_session.has_leftover_source_snapmirrors(
            replica, replica_list)

        mock_src_client.get_snapmirror_destinations.assert_called_once_with(
            source_vserver='src_vserver', source_volume='src_share')
        self.assertTrue(result)

    def test_has_leftover_source_snapmirrors_no_known_destination(self):
        mock_src_client = mock.Mock()
        src_backend_info = ('src_share', 'src_vserver', 'src_backend')
        dst_backend_info = ('dst_share', 'dst_vserver', 'dst_backend')
        self.mock_object(self.dm_session, 'get_backend_info_for_share',
                         mock.Mock(side_effect=[src_backend_info,
                                                dst_backend_info]))
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=mock_src_client))
        # Destination volume does not belong to any known replica.
        self.mock_object(
            mock_src_client, 'get_snapmirror_destinations',
            mock.Mock(return_value=[{'destination-volume': 'unknown_vol'}]))

        replica = {'id': 'src_share'}
        replica_list = [replica, {'id': 'dst_share'}]

        result = self.dm_session.has_leftover_source_snapmirrors(
            replica, replica_list)

        self.assertFalse(result)

    def test_has_leftover_source_snapmirrors_source_unreachable(self):
        src_backend_info = ('src_share', 'src_vserver', 'src_backend')
        self.mock_object(self.dm_session, 'get_backend_info_for_share',
                         mock.Mock(return_value=src_backend_info))
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(side_effect=Exception('unreachable')))

        replica = {'id': 'src_share'}
        replica_list = [replica, {'id': 'dst_share'}]

        result = self.dm_session.has_leftover_source_snapmirrors(
            replica, replica_list)

        self.assertFalse(result)

    def test_has_leftover_source_snapmirrors_list_error(self):
        mock_src_client = mock.Mock()
        src_backend_info = ('src_share', 'src_vserver', 'src_backend')
        dst_backend_info = ('dst_share', 'dst_vserver', 'dst_backend')
        self.mock_object(self.dm_session, 'get_backend_info_for_share',
                         mock.Mock(side_effect=[src_backend_info,
                                                dst_backend_info]))
        self.mock_object(data_motion, 'get_client_for_backend',
                         mock.Mock(return_value=mock_src_client))
        self.mock_object(mock_src_client, 'get_snapmirror_destinations',
                         mock.Mock(side_effect=netapp_api.NaApiError()))

        replica = {'id': 'src_share'}
        replica_list = [replica, {'id': 'dst_share'}]

        result = self.dm_session.has_leftover_source_snapmirrors(
            replica, replica_list)

        self.assertFalse(result)

    def test_get_most_available_aggr_of_vserver(self):
        vserver_client = mock.Mock()
        aggr_space_attr = {fake.AGGREGATE: {'available': 5678},
                           'aggr2': {'available': 2024}}
        self.mock_object(vserver_client,
                         'get_vserver_aggregate_capacities',
                         mock.Mock(return_value=aggr_space_attr))
        result = self.dm_session.get_most_available_aggr_of_vserver(
            vserver_client)
        self.assertEqual(result, fake.AGGREGATE)

    def test_initialize_and_wait_snapmirror_vol(self):
        vserver_client = mock.Mock()
        snapmirror_info = [{'source-vserver': fake.VSERVER1,
                            'source-volume': "fake_source_vol",
                            'destination-vserver': fake.VSERVER2,
                            'destination-volume': "fake_des_vol",
                            'relationship-status': "idle"}]
        self.mock_object(vserver_client,
                         'get_snapmirrors',
                         mock.Mock(return_value=snapmirror_info))

        (self.dm_session.
         initialize_and_wait_snapmirror_vol(vserver_client,
                                            fake.VSERVER1,
                                            fake.FLEXVOL_NAME,
                                            fake.VSERVER2,
                                            fake.FLEXVOL_NAME_1,
                                            source_snapshot=None,
                                            transfer_priority=None,
                                            timeout=300))
        (vserver_client.initialize_snapmirror_vol.
         assert_called_once_with(mock.ANY,
                                 mock.ANY,
                                 mock.ANY,
                                 mock.ANY,
                                 source_snapshot=mock.ANY,
                                 transfer_priority=mock.ANY,
                                 ))

    def test_get_policy_from_share_replica_metadata_with_sync_policy(self):
        share = copy.deepcopy(fake.SHARE)
        share['metadata'] = {'replication_policy': 'Sync'}
        policy, is_sync_policy = (
            self.dm_session.get_policy_from_share_replica_metadata(share))
        self.assertEqual('Sync', policy)
        self.assertTrue(is_sync_policy)

    def test_get_policy_from_share_replica_metadata_without_metadata(self):
        share = copy.deepcopy(fake.SHARE)
        policy, is_sync_policy = (
            self.dm_session.get_policy_from_share_replica_metadata(share))
        self.assertEqual('MirrorAllSnapshots', policy)
        self.assertFalse(is_sync_policy)

    def test_create_share_server_replica(self):
        source_ss = copy.deepcopy(fake.SHARE_SERVER)
        source_ss['backend_details']['vserver_name'] = 'src_vs'
        fake_ports = '{"alloc-1": "10.0.0.1", "alloc-2": "10.0.0.2"}'
        source_ss['backend_details']['ports'] = fake_ports
        replica_ss = {
            'id': 'replica-uuid-1234',
            'host': fake.SERVER_HOST_2,
        }
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        mock_src_client.get_cluster_name.return_value = (
            fake.CLUSTER_NAME)
        mock_dest_client.get_cluster_name.return_value = (
            fake.CLUSTER_NAME_2)
        self.mock_object(
            self.dm_session, 'get_backend_name_and_config_obj',
            mock.Mock(return_value=(fake.BACKEND_NAME, None)))
        self.mock_object(
            self.dm_session, 'get_vserver_from_share_server',
            mock.Mock(return_value='src_vs'))
        self.mock_object(
            data_motion, 'get_client_for_backend',
            mock.Mock(side_effect=[mock_src_client, mock_dest_client]))
        mock_config = na_fakes.create_configuration()
        mock_config.netapp_vserver_name_template = 'os_%s'
        mock_config.netapp_aggregate_name_search_pattern = 'aggr.*'
        self.mock_object(
            data_motion, 'get_backend_configuration',
            mock.Mock(return_value=mock_config))
        self.mock_object(
            self.dm_session, '_validate_smas_prerequisites')
        mock_dest_client.get_snapmirror_relationships.return_value = [
            {'uuid': c_fake.SVM_SM_RELATIONSHIP_UUID}]
        mock_dest_client.get_vserver_peers.return_value = []
        mock_dest_client.list_non_root_aggregates.return_value = [
            'aggr1', 'other', 'aggr2']
        mock_src_client._get_volumes_on_svm.return_value = [
            {'name': 'share_vol_1'}, {'name': 'share_vol_2'}]
        mock_dest_client.get_svm_snapmirror_by_id.return_value = {
            'state': 'in_sync', 'healthy': True,
        }

        dp_dest_name = 'os_replica-uuid-1234'
        result = self.dm_session.create_share_server_replica(
            source_ss, replica_ss, 'sync',
            replication_policy='AutomatedFailOver')

        expected = {
            'relationship_uuid': c_fake.SVM_SM_RELATIONSHIP_UUID,
            'replica_status': constants.REPLICA_STATE_IN_SYNC,
            'backend_details': {
                'vserver_name': dp_dest_name,
                'ports': fake_ports,
            },
        }
        self.assertEqual(expected, result)
        mock_dest_client.create_vserver_dp_destination.assert_called_once_with(
            dp_dest_name, ['aggr1', 'aggr2'], None,
            mock_config.netapp_delete_retention_hours)
        mock_dest_client.disable_vserver_web_services.assert_called_once_with(
            dp_dest_name)
        mock_dest_client.create_vserver_peer.assert_called_once_with(
            dp_dest_name, 'src_vs', peer_cluster_name=fake.CLUSTER_NAME)
        mock_src_client.accept_vserver_peer.assert_called_once_with(
            'src_vs', dp_dest_name)
        mock_create = mock_dest_client.create_snapmirror_relationship
        mock_create.assert_called_once_with(
            'src_vs:', dp_dest_name + ':',
            source_cluster_name=fake.CLUSTER_NAME,
            destination_cluster_name=fake.CLUSTER_NAME_2,
            policy_name='AutomatedFailOver',
            create_destination=False)
        # Source data volumes protected before init; root left untouched.
        mock_src_client._get_volumes_on_svm.assert_called_once_with(
            'src_vs', is_root=False)
        mock_src_client.patch_volume.assert_has_calls([
            mock.call('src_vs', 'share_vol_1',
                      {'smas_protection': na_utils.SMAS_PROTECTION_PROTECTED}),
            mock.call('src_vs', 'share_vol_2',
                      {'smas_protection': na_utils.SMAS_PROTECTION_PROTECTED}),
        ])
        mock_dest_client.update_snapmirror_state.assert_called_once_with(
            c_fake.SVM_SM_RELATIONSHIP_UUID,
            state=na_utils.SM_IN_SYNC_STATE)

    def test_create_share_server_replica_failure(self):
        source_ss = copy.deepcopy(fake.SHARE_SERVER)
        source_ss['backend_details']['vserver_name'] = 'src_vs'
        replica_ss = {
            'id': 'replica-uuid-1234',
            'host': fake.SERVER_HOST_2,
        }
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        mock_src_client.get_cluster_name.return_value = (
            fake.CLUSTER_NAME)
        mock_dest_client.get_cluster_name.return_value = (
            fake.CLUSTER_NAME_2)
        self.mock_object(
            self.dm_session, 'get_backend_name_and_config_obj',
            mock.Mock(return_value=(fake.BACKEND_NAME, None)))
        self.mock_object(
            self.dm_session, 'get_vserver_from_share_server',
            mock.Mock(return_value='src_vs'))
        self.mock_object(
            data_motion, 'get_client_for_backend',
            mock.Mock(side_effect=[mock_src_client, mock_dest_client]))
        mock_config = na_fakes.create_configuration()
        mock_config.netapp_vserver_name_template = 'os_%s'
        mock_config.netapp_aggregate_name_search_pattern = 'aggr.*'
        self.mock_object(
            data_motion, 'get_backend_configuration',
            mock.Mock(return_value=mock_config))
        self.mock_object(
            self.dm_session, '_validate_smas_prerequisites')
        mock_dest_client.get_vserver_peers.return_value = []
        mock_dest_client.list_non_root_aggregates.return_value = ['aggr1']
        # Fail after the SVM and peer have been created.
        mock_dest_client.create_snapmirror_relationship.side_effect = (
            Exception('boom'))
        mock_cleanup = self.mock_object(
            self.dm_session, '_cleanup_failed_replica_create')

        self.assertRaises(
            exception.NetAppException,
            self.dm_session.create_share_server_replica,
            source_ss, replica_ss, 'sync',
            replication_policy='AutomatedFailOver')

        # SVM + peer were created before the failing relationship call, so
        # cleanup is invoked with those flags set and no relationship uuid.
        mock_cleanup.assert_called_once_with(
            mock_src_client, mock_dest_client, fake.BACKEND_NAME_2, 'src_vs',
            'os_replica-uuid-1234', None, True, True)

    def test_protect_source_volumes(self):
        mock_src_client = mock.Mock()
        mock_src_client._get_volumes_on_svm.return_value = [
            {'name': 'vol_a'}, {'name': 'vol_b'}]

        self.dm_session._protect_source_volumes(mock_src_client, 'src_vs')

        # Only non-root data volumes are listed and protected; the root is
        # left untouched (ONTAP rejects smas_protection changes on it).
        mock_src_client._get_volumes_on_svm.assert_called_once_with(
            'src_vs', is_root=False)
        mock_src_client.patch_volume.assert_has_calls([
            mock.call('src_vs', 'vol_a',
                      {'smas_protection': na_utils.SMAS_PROTECTION_PROTECTED}),
            mock.call('src_vs', 'vol_b',
                      {'smas_protection': na_utils.SMAS_PROTECTION_PROTECTED}),
        ])
        self.assertEqual(2, mock_src_client.patch_volume.call_count)

    def test_cleanup_failed_replica_create_deletes_svm(self):
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        mock_dp_dest_client = mock.Mock()
        self.mock_object(
            data_motion, 'get_client_for_backend',
            mock.Mock(return_value=mock_dp_dest_client))

        self.dm_session._cleanup_failed_replica_create(
            mock_src_client, mock_dest_client, fake.BACKEND_NAME_2, 'src_vs',
            'dp_dest_svm', c_fake.SVM_SM_RELATIONSHIP_UUID,
            peer_created=True, svm_created=True)

        # Relationship, peer, and the dp-destination SVM are all torn down.
        mock_rel_delete = mock_dest_client.delete_snapmirror_relationship
        mock_rel_delete.assert_called_once_with(
            c_fake.SVM_SM_RELATIONSHIP_UUID)
        mock_dest_client.delete_vserver_peer.assert_called_once_with(
            'dp_dest_svm', 'src_vs')
        data_motion.get_client_for_backend.assert_called_once_with(
            fake.BACKEND_NAME_2, vserver_name='dp_dest_svm',
            force_rest_client=True)
        mock_dest_client.delete_vserver.assert_called_once_with(
            'dp_dest_svm', mock_dp_dest_client)

    def test_cleanup_failed_replica_create_svm_not_created(self):
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        self.mock_object(data_motion, 'get_client_for_backend')

        # Nothing was created past the SVM check: no teardown calls.
        self.dm_session._cleanup_failed_replica_create(
            mock_src_client, mock_dest_client, fake.BACKEND_NAME_2, 'src_vs',
            'dp_dest_svm', None, peer_created=False, svm_created=False)

        mock_dest_client.delete_snapmirror_relationship.assert_not_called()
        mock_dest_client.delete_vserver_peer.assert_not_called()
        mock_dest_client.delete_vserver.assert_not_called()
        data_motion.get_client_for_backend.assert_not_called()

    def test_create_share_server_replica_non_smas_policy(self):
        source_ss = copy.deepcopy(fake.SHARE_SERVER)
        source_ss['backend_details']['vserver_name'] = 'src_vs'
        source_ss['backend_details']['ports'] = '{"a": "1.2.3.4"}'
        replica_ss = {
            'id': 'replica-uuid-5678',
            'host': fake.SERVER_HOST_2,
        }
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        mock_src_client.get_cluster_name.return_value = (
            fake.CLUSTER_NAME)
        mock_dest_client.get_cluster_name.return_value = (
            fake.CLUSTER_NAME_2)
        self.mock_object(
            self.dm_session, 'get_backend_name_and_config_obj',
            mock.Mock(return_value=(fake.BACKEND_NAME, None)))
        self.mock_object(
            self.dm_session, 'get_vserver_from_share_server',
            mock.Mock(return_value='src_vs'))
        self.mock_object(
            data_motion, 'get_client_for_backend',
            mock.Mock(side_effect=[mock_src_client, mock_dest_client]))
        mock_config = na_fakes.create_configuration()
        mock_config.netapp_vserver_name_template = 'os_%s'
        mock_config.netapp_aggregate_name_search_pattern = 'aggr.*'
        self.mock_object(
            data_motion, 'get_backend_configuration',
            mock.Mock(return_value=mock_config))
        self.mock_object(
            self.dm_session, '_validate_smas_prerequisites')
        mock_dest_client.get_snapmirror_relationships.return_value = [
            {'uuid': c_fake.SVM_SM_RELATIONSHIP_UUID}]
        mock_dest_client.get_vserver_peers.return_value = []
        mock_dest_client.list_non_root_aggregates.return_value = [
            'aggr1', 'other', 'aggr2']
        mock_src_client._get_volumes_on_svm.return_value = [
            {'name': 'share_vol_1'}, {'name': 'share_vol_2'}]
        mock_dest_client.get_svm_snapmirror_by_id.return_value = {
            'state': 'in_sync', 'healthy': True,
        }

        dp_dest_name = 'os_replica-uuid-5678'
        result = self.dm_session.create_share_server_replica(
            source_ss, replica_ss, 'sync',
            replication_policy='Sync')

        expected_backend_details = {'vserver_name': dp_dest_name}
        self.assertEqual(
            expected_backend_details, result['backend_details'])
        self.assertNotIn('ports', result['backend_details'])

    def test_create_share_server_replica_with_destination_ipspace(self):
        source_ss = copy.deepcopy(fake.SHARE_SERVER)
        source_ss['backend_details']['vserver_name'] = 'src_vs'
        replica_ss = {
            'id': 'replica-uuid-9999',
            'host': fake.SERVER_HOST_2,
        }
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        mock_src_client.get_cluster_name.return_value = (
            fake.CLUSTER_NAME)
        mock_dest_client.get_cluster_name.return_value = (
            fake.CLUSTER_NAME_2)
        self.mock_object(
            self.dm_session, 'get_backend_name_and_config_obj',
            mock.Mock(return_value=(fake.BACKEND_NAME, None)))
        self.mock_object(
            self.dm_session, 'get_vserver_from_share_server',
            mock.Mock(return_value='src_vs'))
        self.mock_object(
            data_motion, 'get_client_for_backend',
            mock.Mock(side_effect=[mock_src_client, mock_dest_client]))
        mock_config = na_fakes.create_configuration()
        mock_config.netapp_vserver_name_template = 'os_%s'
        mock_config.netapp_aggregate_name_search_pattern = 'aggr.*'
        self.mock_object(
            data_motion, 'get_backend_configuration',
            mock.Mock(return_value=mock_config))
        self.mock_object(
            self.dm_session, '_validate_smas_prerequisites')
        mock_dest_client.get_snapmirror_relationships.return_value = [
            {'uuid': c_fake.SVM_SM_RELATIONSHIP_UUID}]
        mock_dest_client.get_vserver_peers.return_value = []
        mock_dest_client.list_non_root_aggregates.return_value = [
            'aggr1', 'other', 'aggr2']
        mock_src_client._get_volumes_on_svm.return_value = [
            {'name': 'share_vol_1'}, {'name': 'share_vol_2'}]
        mock_dest_client.get_svm_snapmirror_by_id.return_value = {
            'state': 'in_sync', 'healthy': True,
        }

        dp_dest_name = 'os_replica-uuid-9999'
        self.dm_session.create_share_server_replica(
            source_ss, replica_ss, 'sync',
            replication_policy='AutomatedFailOver',
            destination_ipspace=fake.IPSPACE)

        # destination_ipspace flows into the pre-created dp-dest SVM only;
        # the relationship create uses create_destination=False.
        mock_dest_client.create_vserver_dp_destination.assert_called_once_with(
            dp_dest_name, ['aggr1', 'aggr2'], fake.IPSPACE,
            mock_config.netapp_delete_retention_hours)
        mock_create = mock_dest_client.create_snapmirror_relationship
        mock_create.assert_called_once_with(
            'src_vs:', dp_dest_name + ':',
            source_cluster_name=fake.CLUSTER_NAME,
            destination_cluster_name=fake.CLUSTER_NAME_2,
            policy_name='AutomatedFailOver',
            create_destination=False)

    @ddt.data(
        ('sync', na_utils.SM_IN_SYNC_STATE),
        ('async', na_utils.SM_SNAPMIRRORED_STATE),
    )
    @ddt.unpack
    def test_get_svm_relationship_init_state(self, repl_type,
                                             expected_state):
        result = self.dm_session._get_svm_relationship_init_state(
            repl_type)
        self.assertEqual(expected_state, result)

    @ddt.data('', None, 'bogus')
    def test_get_svm_relationship_init_state_invalid(self, repl_type):
        self.assertRaises(
            exception.NetAppException,
            self.dm_session._get_svm_relationship_init_state,
            repl_type)

    def test_validate_smas_prerequisites(self):
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        good_version = {
            'version-tuple': (9, 19, 1),
            'version': '9.19.1',
        }
        mock_src_client.get_ontap_version.return_value = good_version
        mock_dest_client.get_ontap_version.return_value = good_version
        mock_src_client.get_cluster_mediators.return_value = (
            c_fake.CLUSTER_MEDIATORS_GET_RESPONSE['records'])

        self.dm_session._validate_smas_prerequisites(
            mock_src_client, mock_dest_client,
            fake.CLUSTER_NAME, fake.CLUSTER_NAME_2)

        mock_src_client.validate_cluster_peering.assert_called_once_with(
            fake.CLUSTER_NAME_2)
        mock_src_client.get_cluster_mediators.assert_called_once_with(
            peer_cluster_name=fake.CLUSTER_NAME_2)

    def test_validate_mediator_reachable(self):
        data_motion.validate_mediator_reachable(
            c_fake.CLUSTER_PEER_NAME,
            c_fake.CLUSTER_MEDIATORS_GET_RESPONSE['records'])

    @ddt.data(
        [],
        c_fake.CLUSTER_MEDIATORS_GET_RESPONSE_UNREACHABLE['records'],
        c_fake.CLUSTER_MEDIATORS_GET_RESPONSE_DISCONNECTED['records'],
    )
    def test_validate_mediator_reachable_error(self, mediator_records):
        self.assertRaises(
            exception.NetAppException,
            data_motion.validate_mediator_reachable,
            c_fake.CLUSTER_PEER_NAME,
            mediator_records)

    @ddt.data(
        ('source', 'destination'),
        ('destination', 'source'),
    )
    @ddt.unpack
    def test_validate_smas_prerequisites_version_mismatch(
            self, low_side, high_side):
        mock_src_client = mock.Mock()
        mock_dest_client = mock.Mock()
        low_version = {
            'version-tuple': (9, 1, 0),
            'version': '9.1.0',
        }
        high_version = {
            'version-tuple': (9, 19, 1),
            'version': '9.19.1',
        }
        if low_side == 'source':
            mock_src_client.get_ontap_version.return_value = (
                low_version)
            mock_dest_client.get_ontap_version.return_value = (
                high_version)
        else:
            mock_src_client.get_ontap_version.return_value = (
                high_version)
            mock_dest_client.get_ontap_version.return_value = (
                low_version)

        self.assertRaises(
            exception.NetAppException,
            self.dm_session._validate_smas_prerequisites,
            mock_src_client, mock_dest_client,
            fake.CLUSTER_NAME, fake.CLUSTER_NAME_2)

    def test_get_matching_aggregates(self):
        mock_client = mock.Mock()
        mock_client.list_non_root_aggregates.return_value = [
            'aggr1', 'other', 'aggr2']
        mock_config = mock.Mock()
        mock_config.netapp_aggregate_name_search_pattern = 'aggr.*'

        result = self.dm_session._get_matching_aggregates(
            mock_client, mock_config)

        self.assertEqual(['aggr1', 'aggr2'], result)

    @ddt.data(
        ({'state': 'in_sync', 'healthy': True},
         constants.REPLICA_STATE_IN_SYNC),
        ({'state': 'snapmirrored', 'healthy': True},
         constants.REPLICA_STATE_IN_SYNC),
        ({'state': 'in_sync', 'healthy': False},
         constants.REPLICA_STATE_OUT_OF_SYNC),
        ({'state': 'transferring', 'healthy': True},
         constants.REPLICA_STATE_OUT_OF_SYNC),
        ({},
         constants.REPLICA_STATE_OUT_OF_SYNC),
    )
    @ddt.unpack
    def test_map_snapmirror_state_to_replica_status(
            self, relationship, expected):
        result = (
            self.dm_session.map_snapmirror_state_to_replica_status(
                relationship))
        self.assertEqual(expected, result)

    def test_map_snapmirror_state_to_replica_status_logs_reason(self):
        self.mock_object(data_motion.LOG, 'warning')
        relationship = {
            'state': 'out_of_sync',
            'healthy': False,
            'unhealthy_reason': [
                {'message': 'replication lagging'}],
        }

        result = (
            self.dm_session.map_snapmirror_state_to_replica_status(
                relationship))

        self.assertEqual(constants.REPLICA_STATE_OUT_OF_SYNC, result)
        data_motion.LOG.warning.assert_called_once()

    def test_delete_svm_snapmirror_relationship_no_snapmirrors(self):
        self.mock_object(
            self.dm_session, 'get_backend_name_and_config_obj',
            mock.Mock(return_value=(fake.BACKEND_NAME, None)))
        self.mock_object(
            self.dm_session, 'get_vserver_from_share_server',
            mock.Mock(return_value=self.dest_vserver))
        self.mock_object(
            data_motion, 'get_client_for_backend',
            mock.Mock(return_value=self.mock_dest_client))
        self.mock_object(
            self.dm_session, 'get_client_and_vserver_name',
            mock.Mock(return_value=(self.mock_src_client,
                                    self.source_vserver)))
        dest_get_sm = self.mock_dest_client.get_snapmirror_relationships
        dest_get_sm.return_value = []

        self.dm_session.delete_svm_snapmirror_relationship(
            self.fake_src_share_server, self.fake_dest_share_server)

        dest_get_sm.assert_called_once_with(
            self.source_vserver + ':', self.dest_vserver + ':', fields='uuid')
        mock_delete = self.mock_dest_client.delete_snapmirror_relationship
        mock_delete.assert_not_called()

    def test_delete_svm_snapmirror_relationship_no_uuid(self):
        self.mock_object(
            self.dm_session, 'get_client_and_vserver_name',
            mock.Mock(side_effect=[
                (self.mock_dest_client, self.dest_vserver),
                (self.mock_src_client, self.source_vserver),
            ]))
        self.mock_dest_client.get_snapmirror_relationships.return_value = [
            {'state': 'snapmirrored'}]

        self.dm_session.delete_svm_snapmirror_relationship(
            self.fake_src_share_server, self.fake_dest_share_server)

        mock_delete = self.mock_dest_client.delete_snapmirror_relationship
        mock_delete.assert_not_called()

    def test_delete_svm_snapmirror_relationship(self):
        from manila.tests.share.drivers.netapp.dataontap.client import (
            fakes as c_fake)
        self.mock_object(
            self.dm_session, 'get_client_and_vserver_name',
            mock.Mock(side_effect=[
                (self.mock_dest_client, self.dest_vserver),
                (self.mock_src_client, self.source_vserver),
            ]))
        self.mock_dest_client.get_snapmirror_relationships.return_value = [
            {'uuid': c_fake.SVM_SM_RELATIONSHIP_UUID}]

        self.dm_session.delete_svm_snapmirror_relationship(
            self.fake_src_share_server, self.fake_dest_share_server)

        mock_delete = self.mock_dest_client.delete_snapmirror_relationship
        mock_delete.assert_called_once_with(
            c_fake.SVM_SM_RELATIONSHIP_UUID)

    def test_convert_svm_to_default_subtype_vserver_info_none(self):
        mock_client = mock.Mock()
        mock_client.get_vserver_info.return_value = None

        self.dm_session.convert_svm_to_default_subtype(
            fake.VSERVER1, mock_client, timeout=10)

        mock_client.get_vserver_info.assert_called_once_with(fake.VSERVER1)
        mock_client.break_snapmirror_svm.assert_not_called()
