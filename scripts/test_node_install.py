#!/usr/bin/env python3
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch


def module(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), Path(__file__).with_name(name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


install = module('node-install')


class Response(io.BytesIO):
    def __init__(self, content, status=200, headers=None):
        super().__init__(content)
        self.status, self.headers, self.url = status, headers or {}, 'https://download.test/runtime'


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_architecture_and_asset_selection(self):
        pins = json.loads((Path(__file__).parents[1] / 'config/node-install-runtime.json').read_text())
        for machine, arch in [('x86_64', 'amd64'), ('aarch64', 'arm64')]:
            self.assertEqual(install.architecture(machine), arch)
            for kind in ['runc', 'containerd']:
                self.assertIn(arch, pins[kind][arch]['url'])
                self.assertEqual(len(pins[kind][arch]['sha256']), 64)
        with self.assertRaises(install.InstallError):
            install.architecture('i386')

    def test_certificate_mismatch_rejected_before_credentials_or_install(self):
        with patch.object(install.ssl, 'get_server_certificate', return_value='untrusted'), \
             patch.object(install.ssl, 'PEM_cert_to_DER_cert', return_value=b'untrusted'), \
             patch.object(install.ssl, 'create_default_context') as context:
            with self.assertRaises(install.InstallError):
                install.trust_manager('manager', 19443, 'a' * 64)
            context.assert_not_called()

    def test_download_reuses_verified_file_and_rejects_corruption(self):
        data = b'verified artifact'
        target = self.root / 'runtime'
        with patch.object(install, 'urlopen', return_value=Response(data)):
            install.download('https://download.test/runtime', target, hashlib.sha256(data).hexdigest(), len(data))
        with patch.object(install, 'urlopen', side_effect=AssertionError('downloaded verified cache')):
            install.download('https://download.test/runtime', target, hashlib.sha256(data).hexdigest(), len(data))
        with patch.object(install, 'urlopen', return_value=Response(b'corrupt')):
            with self.assertRaises(install.InstallError):
                install.download('https://download.test/runtime', self.root/'bad', 'a'*64, 7)
        self.assertFalse((self.root/'bad').exists())

    def test_download_resumes_and_validates_content_range(self):
        data = b'abcdefghij'
        target = self.root/'runtime'
        target.with_suffix('.partial').write_bytes(data[:4])
        def fetch(request, **_):
            self.assertEqual(request.get_header('Range'), 'bytes=4-')
            return Response(data[4:],206,{'Content-Range':'bytes 4-9/10'})
        with patch.object(install,'urlopen',side_effect=fetch):
            install.download('https://download.test/runtime',target,hashlib.sha256(data).hexdigest(),len(data))
        self.assertEqual(target.read_bytes(),data)

    def test_unsafe_archives_rejected(self):
        for name, kind in [('../escape',tarfile.REGTYPE),('/absolute',tarfile.REGTYPE),('link',tarfile.SYMTYPE)]:
            archive=self.root/'bad.tar.gz'
            with tarfile.open(archive,'w:gz') as output:
                item=tarfile.TarInfo(name);item.type=kind
                output.addfile(item)
            with self.assertRaises(install.InstallError):
                install.extract(archive,self.root/'out',1024)
        self.assertFalse((self.root/'out').exists())

    def test_existing_allocation_rejected_without_changes(self):
        (self.root/'etc/kubernetes').mkdir(parents=True)
        (self.root/'etc/os-release').write_text('ID=ubuntu\nVERSION_ID="24.04"\n')
        (self.root/'etc/kubernetes/kubelet.conf').write_text('preserve')
        with self.assertRaises(install.InstallError):
            install.preflight(self.root)
        self.assertEqual((self.root/'etc/kubernetes/kubelet.conf').read_text(),'preserve')

    def test_ambiguous_mutation_not_replayed(self):
        instance=object.__new__(install.Installer)
        instance.state={'steps':{'node':'started'}}
        with self.assertRaises(install.InstallError):
            instance.step('node','prepare',lambda:self.fail('replayed mutation'))

    def test_dependencies_do_not_upgrade_runtimes_drivers_or_remove_packages(self):
        install.validate_apt_plan('Inst libevent-core-2.1-7t64 [old] (new Ubuntu)\nInst openvswitch-switch (new Ubuntu)')
        for change in ['Remv docker.io [old]', 'Inst docker.io [old] (new)', 'Inst nvidia-driver-470 [old] (new)', 'Inst systemd [old] (new)']:
            with self.assertRaises(install.InstallError):
                install.validate_apt_plan(change)

    def test_standalone_script_matches_source_and_bundle_has_no_credentials(self):
        builder=module('build-node-install-script')
        self.assertEqual((Path(__file__).parents[1]/'install-node.sh').read_text(),builder.content())
        packer=module('package-node-installer')
        packer.pack(self.root/'installer.tar.gz')
        with tarfile.open(self.root/'installer.tar.gz') as archive:
            names=archive.getnames()
        self.assertIn('config/node-artifacts.json',names)
        self.assertIn('scripts/vxnip-node-agent.py',names)
        self.assertFalse(any(name.endswith(('.key','config.json')) for name in names))


if __name__=='__main__':
    unittest.main()
