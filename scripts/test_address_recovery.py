"""Offline worker readdressing: durable retries, original ownership, data preservation."""
import importlib.util
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('address_agent', SCRIPTS/'vxnip-node-agent.py')
agent = importlib.util.module_from_spec(spec); spec.loader.exec_module(agent)


class DetectionTests(unittest.TestCase):
    def hardware(self, first, second='10.1.0.20'):
        return {'interfaces':[{'name':'eth0','addresses':[first+'/24']}, {'name':'vpn0','addresses':[second+'/24']}]}

    def test_existing_address_is_preserved_without_a_new_route_choice(self):
        self.assertEqual(agent.current_address({'nodeIP':'10.0.0.20'}, self.hardware('10.0.0.20')), ('10.0.0.20','eth0'))

    def test_dhcp_change_uses_same_selected_interface(self):
        config = {'nodeIP':'10.0.0.20','nodeInterface':'eth0'}
        self.assertEqual(agent.current_address(config, self.hardware('10.0.0.30')), ('10.0.0.30','eth0'))
        self.assertEqual(config['nodeIP'], '10.0.0.20')

    def test_missing_runtime_interface_does_not_silently_switch_to_another_vpn(self):
        with self.assertRaisesRegex(ValueError,'selected runtime'):
            agent.current_address({'nodeIP':'10.0.0.20','nodeInterface':'missing0'}, self.hardware('10.0.0.30'))

    def test_unbound_legacy_config_uses_a_verified_route_source(self):
        config = {'nodeIP':'10.0.0.20','endpoint':'https://manager.example:19443'}
        with patch.object(agent.socket,'getaddrinfo',return_value=[(None,None,None,None,('10.0.0.10',0))]):
            self.assertEqual(agent.current_address(config, self.hardware('10.0.0.30'),
                lambda *a,**kw:'[{"dev":"eth0","prefsrc":"10.0.0.30"}]'), ('10.0.0.30','eth0'))
            with self.assertRaisesRegex(ValueError,'unique runtime'):
                agent.current_address(config, self.hardware('10.0.0.30'), lambda *a,**kw:'[{"prefsrc":"10.0.0.99"}]')


class HelperRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ns = runpy.run_path(str(SCRIPTS/'vxnip-kubeadm'))
        self.recover = self.ns['readdress_nvke']; self.globals = self.recover.__globals__
        self.uid = '12345678-1234-1234-1234-123456789abc'
        self.plan = {'id':'a'*32,'fromIP':'10.0.0.20','toIP':'10.0.0.30'}
        self.state = {'uid':self.uid,'mode':'nvke','phase':'complete','unit':'nvke-agent.service',
                      'nodeIP':'10.0.0.20','digest':'original-bootstrap-digest'}
        self.env = self.root/'kubelet.env'; self.dropin = self.root/'kubelet.conf'; self.flags = self.root/'kubeadm-flags.env'
        self.env.write_text(f'KUBELET_EXTRA_ARGS="--provider-id=vxnip://{self.uid} --node-ip=10.0.0.20"\n')
        self.dropin.write_text(f'[Service]\nEnvironmentFile={self.env}\n')
        self.flags.write_text('KUBELET_KUBEADM_ARGS="--node-ip=10.0.0.20 --container-runtime-endpoint=unix:///isolated.sock"\n')
        self.models = self.root/'weights'; self.models.write_bytes(b'precious model weights'); self.inode = self.models.stat().st_ino
        self.services = Mock()
        patches = {'ROOT':self.root,'STATE':self.root/'current.json','PKI':self.root/'pki',
                   'KUBELET_ENV':self.env,'KUBELET_DROPIN':self.dropin,'KUBEADM_FLAGS':self.flags,
                   'ADDRESS_STATE':self.root/'addresses','systemctl':self.services}
        self.patch = patch.dict(self.globals, patches); self.patch.start(); self.addCleanup(self.patch.stop)
        self.commands = patch.object(self.globals['subprocess'],'check_output',return_value=json.dumps([
            {'addr_info':[{'family':'inet','local':'10.0.0.30'}]}]))
        self.commands.start(); self.addCleanup(self.commands.stop)

    def test_recovery_updates_owned_worker_configuration_and_preserves_identity_and_models(self):
        self.recover(self.uid,self.state,self.plan)
        self.assertIn('--node-ip=10.0.0.30',self.env.read_text())
        self.assertIn('--node-ip=10.0.0.30',self.flags.read_text())
        self.assertEqual(self.state['digest'],'original-bootstrap-digest')
        self.assertEqual(self.models.read_bytes(),b'precious model weights')
        self.assertEqual(self.models.stat().st_ino,self.inode)
        self.assertEqual(self.services.call_args_list[0].args,('stop','kubelet.service'))
        self.assertEqual(self.services.call_args_list[-1].args,('restart','kubelet.service'))
        self.services.reset_mock(); self.recover(self.uid,self.state,self.plan); self.services.assert_not_called()

    def test_lost_restart_reply_resumes_from_durable_configuration_without_reset(self):
        def fail_restart(*args):
            if args[0]=='restart': raise OSError('lost reply')
        self.services.side_effect=fail_restart
        with self.assertRaises(OSError): self.recover(self.uid,self.state,self.plan)
        checkpoint=json.loads((self.root/'addresses'/('a'*32+'.json')).read_text())
        self.assertEqual(checkpoint['phase'],'written')
        self.services.side_effect=None
        self.recover(self.uid,self.state,self.plan)
        self.assertEqual(json.loads((self.root/'addresses'/('a'*32+'.json')).read_text())['phase'],'complete')
        self.assertEqual(self.models.stat().st_ino,self.inode)

    def test_wrong_owner_control_plane_and_custom_configuration_are_preserved(self):
        original=self.env.read_bytes()
        for state in [dict(self.state,uid='other'),dict(self.state,phase='started'),dict(self.state,mode='kubeadm')]:
            with self.assertRaises(self.ns['HelperError']): self.recover(self.uid,state,self.plan)
        (self.root/'pki').mkdir(); (self.root/'pki/apiserver.crt').write_text('control-plane marker')
        with self.assertRaises(self.ns['HelperError']): self.recover(self.uid,self.state,self.plan)
        (self.root/'pki/apiserver.crt').unlink(); self.env.write_text('custom configuration')
        with self.assertRaises(self.ns['HelperError']): self.recover(self.uid,self.state,self.plan)
        self.services.assert_not_called(); self.assertEqual(original.decode().count('--node-ip='),1)

    def test_other_address_checkpoint_is_not_overwritten(self):
        directory=self.root/'addresses'; directory.mkdir()
        record=directory/('a'*32+'.json'); record.write_text(json.dumps(dict(self.plan,uid='other',phase='prepared')))
        original=record.read_bytes()
        with self.assertRaises(self.ns['HelperError']): self.recover(self.uid,self.state,self.plan)
        self.assertEqual(record.read_bytes(),original); self.services.assert_not_called()


if __name__ == '__main__': unittest.main()
