#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Validate Corry's profile, branding and job modules without touching any disk."""
from pathlib import Path
import http.client
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import yaml
import jsonschema

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / 'config/corry'
DISTROS = ['edukasaun', 'debion']


def fake_calamares(values=None, configuration=None, call=None, process_output=None):
    """A stand-in for libcalamares: global storage, job configuration and logging.

    @p call answers target_env_call (an exit code); @p process_output answers
    check_target_env_output (a string, or raise CalledProcessError). As in
    Calamares 3.3, target_env_process_output returns only the exit code.
    """
    values = values if values is not None else {}
    log = types.SimpleNamespace(warnings=[], progress=[])

    def default_output(args, *rest):
        return ''
    answer = process_output or default_output

    def check_output(args, stdin='', timeout=0):
        return answer(args, None, stdin, timeout)

    def exit_code_only(args, callback=None, stdin='', timeout=0):
        try:
            answer(args, callback, stdin, timeout)
        except subprocess.CalledProcessError as exc:
            return exc.returncode
        return 0
    return types.SimpleNamespace(
        globalstorage=types.SimpleNamespace(value=lambda key: values.get(key), insert=values.__setitem__,
                                            contains=lambda key: key in values),
        job=types.SimpleNamespace(configuration=configuration or {}, setprogress=log.progress.append),
        utils=types.SimpleNamespace(target_env_call=call or (lambda *args: 0),
                                    target_env_process_output=exit_code_only,
                                    check_target_env_call=call or (lambda *args: 0),
                                    check_target_env_output=check_output,
                                    warning=log.warnings.append, debug=lambda *args: None,
                                    gettext_path=lambda: None, gettext_languages=lambda: []),
        log=log, values=values)


def load_module(name, fake, path=None):
    with patch.dict(sys.modules, {'libcalamares': fake, 'libcalamares.utils': fake.utils}):
        spec = importlib.util.spec_from_file_location(name, path or ROOT / f'src/modules/{name}/main.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module.libcalamares = fake
    return module


def stage(distro, *extra):
    temp = tempfile.TemporaryDirectory()
    subprocess.run(['bash', str(ROOT / 'tools/install-profile.sh'), '--distro', distro,
                    '--image', '/tmp/live/Corry image.squashfs', *extra],
                   env={**os.environ, 'DESTDIR': temp.name}, check=True, stdout=subprocess.PIPE)
    return temp


class SequenceTests(unittest.TestCase):
    def test_schemas_and_sequence(self):
        settings = yaml.safe_load((PROFILE / 'settings.conf').read_text())
        self.assertEqual(settings, yaml.safe_load((ROOT / 'settings.conf').read_text()))
        self.assertTrue(settings['prompt-install'])
        instances = {f"{i['module']}@{i['id']}": i for i in settings['instances']}
        for phase in settings['sequence']:
            for name in next(iter(phase.values())):
                module = ROOT / 'src/modules' / name.split('@')[0]
                self.assertTrue((module / 'module.desc').exists() or (module / 'CMakeLists.txt').exists(), name)
                if '@' in name:
                    self.assertIn(name, instances)
        schemas = {'welcomecheck': 'welcome'}
        for config in (PROFILE / 'modules').glob('*.conf'):
            module = schemas.get(config.stem, config.stem)
            schema = ROOT / f'src/modules/{module}/{module}.schema.yaml'
            if schema.exists():
                jsonschema.Draft7Validator(yaml.safe_load(schema.read_text())).validate(yaml.safe_load(config.read_text()))
        shown = settings['sequence'][0]['show']
        # Corry 1.1: no Init system or Boot loader page. The installed system keeps
        # Debian's defaults, systemd and GRUB.
        self.assertEqual(shown, ['welcome', 'welcome@check', 'locale', 'keyboard', 'partition', 'users', 'summary'])
        self.assertEqual(list(instances), ['welcome@check'])
        jobs = settings['sequence'][1]['exec']
        for removed in ['packagechooser', 'corryprepare', 'corrypackages', 'corrysystem', 'corryinit', 'corrybootloader']:
            self.assertNotIn(removed, [name.split('@')[0] for name in shown + jobs])
            # Corry's own retired modules are gone (packagechooser is upstream's, unused).
            if removed.startswith('corry'):
                self.assertFalse((ROOT / 'src/modules' / removed).exists(), removed)
        for removed in ['corrysystem', 'corrysystem-init', 'corrysystem-bootloader', 'corryinit', 'corrybootloader']:
            self.assertFalse((PROFILE / f'modules/{removed}.conf').exists(), removed)
        self.assertEqual(jobs[0], 'partition')
        # GRUB's package is added to the target before the initramfs and the GRUB
        # configuration; the boot loader is installed last, before unmounting.
        order = ['unpackfs', 'users', 'corrycleanup', 'corryupdate', 'corrygrub', 'initramfs', 'grubcfg', 'bootloader']
        for before, after in zip(order, order[1:]):
            self.assertLess(jobs.index(before), jobs.index(after), (before, after))
        self.assertEqual(jobs[-1], 'umount')
        build = (ROOT / 'tools/build-corry.sh').read_text()
        for name in shown + jobs + ['finished']:
            self.assertIn(' ' + name.split('@')[0] + ' ', build)
        # Upgrades from 1.0 remove the settings of the removed pages and jobs.
        for package in ['corry-edukasaun', 'corry-debion']:
            maintscript = (ROOT / f'debian/{package}.maintscript').read_text()
            for removed in ['corrysystem-init', 'corrysystem-bootloader', 'corryinit', 'corrybootloader']:
                self.assertIn(f'rm_conffile /etc/calamares/modules/{removed}.conf 1.1~\n', maintscript)

    def test_workflows_have_no_duplicate_keys(self):
        # GitHub rejects a workflow file with a repeated key; PyYAML would keep the last one.
        class Strict(yaml.SafeLoader):
            pass

        def mapping(loader, node, deep=False):
            keys = [str(loader.construct_object(key, deep=deep)) for key, _ in node.value]
            self.assertEqual(len(keys), len(set(keys)), keys)
            return yaml.SafeLoader.construct_mapping(loader, node, deep)
        Strict.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
        for workflow in (ROOT / '.github/workflows').glob('*.yml'):
            data = yaml.load(workflow.read_text(), Loader=Strict)
            self.assertIn('jobs', data, workflow.name)
        corry = yaml.safe_load((ROOT / '.github/workflows/corry.yml').read_text())
        self.assertEqual(list(corry['jobs']), ['package', 'e2e', 'release'])
        self.assertEqual(corry['jobs']['release']['needs'], ['package', 'e2e'])
        # Real installations of both distributions with UEFI and BIOS, always with
        # Debian's defaults: systemd and GRUB.
        matrix = corry['jobs']['e2e']['strategy']['matrix']['include']
        self.assertEqual(sorted((m['distro'], m['firmware']) for m in matrix),
                         [('debion', 'bios'), ('debion', 'efi'), ('edukasaun', 'bios'), ('edukasaun', 'efi')])
        for entry in matrix:
            self.assertEqual(entry['debian'], {'edukasaun': 'stable', 'debion': 'testing'}[entry['distro']])
            self.assertNotIn('init', entry)
            self.assertNotIn('loader', entry)

    def test_profile_choices(self):
        modules = PROFILE / 'modules'
        partition = yaml.safe_load((modules / 'partition.conf').read_text())
        self.assertEqual(partition['defaultFileSystemType'], 'btrfs')
        self.assertEqual(partition['efi']['recommendedSize'], '300MiB')
        users = yaml.safe_load((modules / 'users.conf').read_text())
        self.assertTrue(users['setRootPassword'])
        self.assertTrue(users['doReusePassword'])
        greeting = yaml.safe_load((modules / 'welcome.conf').read_text())
        check = yaml.safe_load((modules / 'welcomecheck.conf').read_text())
        self.assertEqual((greeting['corryPage'], check['corryPage']), ('greeting', 'check'))
        self.assertEqual(greeting['requirements']['check'], [])
        self.assertIn('internet', check['requirements']['check'])
        self.assertNotIn('internet', check['requirements']['required'])
        grub = yaml.safe_load((modules / 'grubcfg.conf').read_text())
        self.assertFalse(grub['defaults']['GRUB_DISABLE_OS_PROBER'])
        # Timor-Leste: Dili is preselected; the live session's clock is left alone.
        locale = yaml.safe_load((modules / 'locale.conf').read_text())
        self.assertEqual((locale['region'], locale['zone']), ('Asia', 'Dili'))
        self.assertFalse(locale['useSystemTimezone'])
        self.assertEqual(locale['geoip']['style'], 'none')
        self.assertEqual((ROOT / 'VERSION').read_text().strip(), '1.1')

    def test_documented_test_count(self):
        count = len(re.findall(r'^    def test_', Path(__file__).read_text(), re.M))
        self.assertIn(f'`tools/test-profile.py` ({count} tests)', (ROOT / 'docs/CORRY-DEVELOPMENT.md').read_text())


class BrandingTests(unittest.TestCase):
    def branding(self):
        spec = importlib.util.spec_from_file_location('corry_branding', ROOT / 'tools/corry-branding.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_both_distro_profiles_are_separate_and_complete(self):
        names = []
        for distro in DISTROS:
            with stage(distro) as temp:
                root = Path(temp)
                config = root / 'etc/calamares'
                brand = config / 'branding/corry'
                desc = yaml.safe_load((brand / 'branding.desc').read_text())
                names.append(desc['strings']['productName'])
                branding = self.branding()
                data = branding.load(ROOT / f'config/distros/{distro}')
                theme = data['theme-data']
                self.assertEqual(desc['sidebar'], 'qml,' + theme['layout'])
                self.assertTrue((brand / desc['images']['productWelcome']).is_file())
                source = yaml.safe_load((ROOT / f'config/distros/{distro}/distro.yaml').read_text())
                slides = json.loads((brand / 'slides/Slides.js').read_text().split('var slides = ')[1].rstrip(';\n'))
                self.assertGreaterEqual(len(slides), 5)
                for slide in slides:
                    self.assertTrue((brand / 'slides' / slide['image']).is_file())
                    self.assertTrue(slide['title'].isascii() and slide['description'].isascii())
                # Images only: no video anywhere in the profile.
                media = json.loads((brand / 'media.js').read_text().split('var media = ')[1].rstrip(';\n'))
                self.assertEqual(sorted(media), ['poster', 'sound', 'volume'])
                self.assertTrue((brand / media['poster']).is_file())
                self.assertTrue((brand / media['sound']).is_file())
                self.assertFalse(list(brand.rglob('*.webm')) + list(brand.rglob('CorryVideo*')))
                self.assertNotIn('video', (brand / 'welcome-media.qml').read_text().lower())
                version = (ROOT / 'VERSION').read_text().strip()
                values = branding.tokens(data)
                # Every themed file is its source with the theme tokens and the version
                # filled in, and no token is left.
                for themed in branding.THEMED:
                    expected = branding.themed_text((ROOT / 'src/branding/corry' / themed).read_text(), values, themed)
                    expected = expected.replace('@CORRY_VERSION@', version)
                    text = (brand / themed).read_text()
                    self.assertEqual(text, expected, themed)
                    self.assertIsNone(branding.TOKEN.search(text), themed)
                stylesheet = (brand / 'stylesheet.qss').read_text()
                for key in ['page', 'accent', 'accent-light', 'accent-dark', 'surface', 'text']:
                    self.assertIn(data['colors'][key], stylesheet, key)
                header = (brand / 'calamares-sidebar.qml').read_text()
                self.assertEqual(header, branding.themed_text(
                    (ROOT / 'src/branding/corry' / branding.HEADERS[theme['layout']]).read_text(), values,
                    'header').replace('@CORRY_VERSION@', version))
                self.assertIn(version, header)
                for source_header in branding.HEADERS.values():
                    self.assertFalse((brand / source_header).exists(), source_header)
                # GRUB's EFI directory is what Debian's grub-efi upgrades derive from
                # GRUB_DISTRIBUTOR (the boot menu name), so updates refresh it.
                efi = {'edukasaun': 'edukasaun', 'debion': 'debion'}[distro]
                self.assertEqual(yaml.safe_load((config / 'modules/bootloader.conf').read_text())['efiBootloaderId'], efi)
                self.assertEqual(desc['strings']['bootloaderEntryName'], {'edukasaun': 'Edukasaun', 'debion': 'DebION'}[distro])
                self.assertFalse((config / 'modules/packagechooser.conf').exists())
                # Logo: Edukasaun OS has its own; DebION shows the Corry mark in its colors.
                # The same file is the window icon and the desktop shortcut icon.
                logo = {'edukasaun': 'logo.svg', 'debion': 'corry-mark.svg'}[distro]
                self.assertEqual((desc['images']['productLogo'], desc['images']['productIcon']), (logo, logo))
                icon = root / 'usr/share/icons/hicolor/scalable/apps/corry-installer.svg'
                self.assertEqual(icon.read_bytes(), (brand / logo).read_bytes())
                if source['logo']:
                    self.assertEqual((brand / logo).read_bytes(),
                                     (ROOT / f'config/distros/{distro}' / source['logo']).read_bytes())
                grub = yaml.safe_load((config / 'modules/corrygrub.conf').read_text())
                self.assertEqual(grub['medium'], '/tmp')
                self.assertEqual(grub['checkUrl'], source['internet-check-url'])
                self.assertEqual(yaml.safe_load((config / 'modules/corryupdate.conf').read_text())['checkUrl'],
                                 source['internet-check-url'])
                self.assertEqual(yaml.safe_load((config / 'modules/unpackfs.conf').read_text())['unpack'][0]['source'],
                                 '/tmp/live/Corry image.squashfs')
                launcher = (root / 'usr/share/applications/corry-installer.desktop').read_text()
                self.assertIn('Name=Install ' + desc['strings']['productName'] + '\n', launcher)
                self.assertFalse((root / 'etc/skel').exists())  # Desktop icon comes from the autostart helper.
                self.assertIn('/usr/lib/corry/corry-desktop-icon',
                              (root / 'etc/xdg/autostart/corry-desktop-icon.desktop').read_text())
                self.assertFalse((root / 'etc/xdg/autostart/corry-installer.desktop').exists())
                for hidden in ['calamares', 'install-debian']:
                    self.assertIn('Hidden=true', (root / f'usr/local/share/applications/{hidden}.desktop').read_text())
                self.assertIn('/usr/bin/corry-installer', (root / 'usr/local/bin/install-debian').read_text())
                manifest = (root / 'usr/lib/corry/manifest').read_text().split()
                for path in ['/etc/calamares', '/usr/bin/corry-installer', '/usr/lib/corry']:
                    self.assertIn(path, manifest)
        self.assertEqual(names, ['Edukasaun OS', 'DebION GNU/Linux'])
        # The two distributions: Edukasaun on Debian stable with the warm pastel
        # theme and a side menu; DebION on Debian testing with the soft blue one.
        branding = self.branding()
        edukasaun, debion = (branding.load(ROOT / f'config/distros/{d}') for d in DISTROS)
        self.assertEqual((edukasaun['debian'], edukasaun['theme'], edukasaun['theme-data']['layout']),
                         ('stable', 'warm-pastel', 'left'))
        self.assertEqual((debion['debian'], debion['theme'], debion['theme-data']['layout']),
                         ('testing', 'soft-blue', 'top'))
        with stage('edukasaun', '--autostart') as temp:
            self.assertIn('Exec=corry-installer', (Path(temp) / 'etc/xdg/autostart/corry-installer.desktop').read_text())

    def test_package_mode_writes_only_profile_files(self):
        with stage('debion', '--package') as temp:
            root = Path(temp)
            files = sorted(str(p.relative_to(root)) for p in root.rglob('*') if p.is_file() or p.is_symlink())
            self.assertTrue(all(f.startswith(('etc/calamares/', 'usr/share/applications/', 'usr/bin/install-debian',
                                              'usr/share/icons/hicolor/scalable/apps/corry-installer.svg'))
                                for f in files), files)
            self.assertEqual(os.readlink(root / 'usr/bin/install-debian'), 'corry-installer')
            self.assertIn('Name=Install DebION GNU/Linux', (root / 'usr/share/applications/corry-installer.desktop').read_text())

    def test_debian_packaging(self):
        control = (ROOT / 'debian/control').read_text()
        packages = {block.split('\n')[0]: block for block in control.split('\nPackage: ')[1:]}
        # One complete installer package per distribution, nothing else.
        self.assertEqual(sorted(packages), ['corry-debion', 'corry-edukasaun'])
        for name, other in [('corry-edukasaun', 'corry-debion'), ('corry-debion', 'corry-edukasaun')]:
            fields = {l.split(':', 1)[0]: l.split(':', 1)[1] for l in packages[name].splitlines() if ':' in l and l[0] != ' '}
            self.assertEqual(fields['Architecture'].strip(), 'any')
            for field in ['Conflicts', 'Replaces']:
                for conflict in [other, 'corry (<< 0.2)', 'calamares', 'calamares-settings-debian']:
                    self.assertIn(conflict, [c.strip() for c in fields[field].split(',')], (name, field))
            self.assertIn('calamares', fields['Provides'])
            install = (ROOT / f'debian/{name}.install').read_text()
            for path in ['usr/bin/calamares', 'tools/remove-calamares', 'tools/corry-desktop-icon', 'tools/corry-session',
                         'config/corry/polkit/io.github.corry-installer.session.policy',
                         'config/corry/apt/80corry-remove-calamares']:
                self.assertIn(path, install)
            postinst = (ROOT / f'debian/{name}.postinst').read_text()
            self.assertIn('corry-desktop-icon --all-users', postinst)
            self.assertIn('remove-calamares --leftovers', postinst)
            self.assertIn('corry-desktop-icon --remove-all', (ROOT / f'debian/{name}.prerm').read_text())
        self.assertIn('Debian stable', packages['corry-edukasaun'])
        self.assertIn('Debian testing', packages['corry-debion'])
        self.assertEqual((ROOT / 'debian/changelog').read_text().split('(')[1].split(')')[0],
                         (ROOT / 'VERSION').read_text().strip())
        rules = (ROOT / 'debian/rules').read_text()
        self.assertIn('--no-automatic-dbgsym', rules)
        build = (ROOT / 'tools/build-corry.sh').read_text()
        block = re.search(r'^KEEP := ((?:.*\\\n)*.*)$', rules, re.M).group(1)
        self.assertEqual(set(block.replace('\\', ' ').split()), set(build.split("keep='")[1].split("'")[0].split()))

    def test_desktop_shortcut_for_every_user(self):
        script = ROOT / 'tools/corry-desktop-icon'
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            bin_dir, launcher = temp / 'bin', temp / 'corry-installer.desktop'
            bin_dir.mkdir()
            launcher.write_text('[Desktop Entry]\nName=Install Edukasaun OS\nExec=corry-installer\n')
            homes = {'user': temp / 'home/user', 'hugo': temp / 'home/hugo'}
            for home in homes.values():
                home.mkdir(parents=True)
            (homes['hugo'] / 'Desktop').mkdir()
            (homes['hugo'] / 'Desktop/notes.desktop').write_text('Exec=other\n')
            passwd = ''.join(f'{u}:x:{1000 + i}:{1000 + i}::{h}:/bin/bash\n' for i, (u, h) in enumerate(homes.items()))
            passwd += f'nobody:x:65534:65534::{temp}:/usr/sbin/nologin\nroot:x:0:0::/root:/bin/bash\n'
            stubs = {
                'getent': f'cat <<"EOF"\n{passwd}EOF',
                # runuser -u USER -- xdg-user-dir DESKTOP: answer per user ("Escritorio" for one).
                # runuser -u USER -- xdg-user-dir DESKTOP answers per user ("Escritorio" for one);
                # other commands run as the test's own user.
                'runuser': f'u=$2; shift 3; if [ "$1" = xdg-user-dir ]; then case "$u" in user) echo {homes["user"]}/Escritorio;; '
                           f'*) echo {homes["hugo"]}/Desktop;; esac; else echo "$u $*" >> {temp}/runuser.log; exec "$@"; fi',
                'install': 'args=""; while [ $# -gt 0 ]; do case "$1" in -o|-g) shift 2;; *) args="$args $1"; shift;; esac; done; exec /usr/bin/install $args',
                'id': 'echo users',
            }
            for name, body in stubs.items():
                (bin_dir / name).write_text('#!/bin/sh\n' + body + '\n')
                (bin_dir / name).chmod(0o755)
            source = script.read_text().replace('/usr/share/applications/corry-installer.desktop', str(launcher))
            env = {'PATH': f'{bin_dir}:/usr/bin:/bin'}
            run = lambda mode: subprocess.run(['sh', '-c', source, 'corry-desktop-icon', mode], env=env, check=True)
            run('--all-users')
            shortcut_user = homes['user'] / 'Escritorio/corry-installer.desktop'
            shortcut_hugo = homes['hugo'] / 'Desktop/corry-installer.desktop'
            for shortcut in (shortcut_user, shortcut_hugo):
                self.assertIn('Exec=corry-installer', shortcut.read_text())
                self.assertTrue(os.access(shortcut, os.X_OK))
            self.assertTrue((homes['hugo'] / '.config/corry/desktop-icon-done').exists())
            # Root never wrote into a home itself: every write ran as the home's owner.
            as_users = (temp / 'runuser.log').read_text()
            self.assertIn('user sh -c mkdir', as_users)
            self.assertIn('hugo sh -c mkdir', as_users)
            self.assertNotIn('install -d -o', script.read_text())
            run('--remove-all')
            self.assertFalse(shortcut_user.exists() or shortcut_hugo.exists())
            self.assertTrue((homes['hugo'] / 'Desktop/notes.desktop').exists())

    def test_remove_calamares_helper(self):
        script = ROOT / 'tools/remove-calamares'
        with tempfile.TemporaryDirectory() as temp:
            bin_dir = Path(temp)
            log = bin_dir / 'log'
            leftover = bin_dir / 'calamares-desktop-icon.desktop'
            kept = bin_dir / 'settings.conf'
            for path in (leftover, kept):
                path.write_text('x')
            (bin_dir / 'dpkg-query').write_text(f'''#!/bin/sh
case "$1" in
 -W) printf 'rc |calamares-settings-debian\\nii |calamares\\n';;
 -L) printf '{leftover}\\n{kept}\\n';;
 -S) case "$2" in {kept}) echo 'corry-edukasaun, calamares-settings-debian: $2';; *) echo 'calamares-settings-debian: $2';; esac;;
esac
''')
            for tool in ['dpkg', 'apt-get']:
                (bin_dir / tool).write_text(f'#!/bin/sh\necho {tool} "$@" >> {log}\n')
            for tool in ['dpkg-query', 'dpkg', 'apt-get']:
                (bin_dir / tool).chmod(0o755)
            env = {'PATH': f'{bin_dir}:/usr/bin:/bin'}
            run = lambda mode: subprocess.run(['sh', str(script), mode], env=env, check=True, stdout=subprocess.PIPE)
            run('--leftovers')
            self.assertFalse(leftover.exists())
            self.assertTrue(kept.exists())
            run('--purge-rc')
            run('--purge')
            lines = log.read_text().splitlines()
            self.assertIn('dpkg --purge calamares-settings-debian', lines)
            self.assertIn('apt-get purge -y calamares calamares-settings-debian', lines)

    def test_branding_validation(self):
        branding = self.branding()
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / 'mine'
            shutil.copytree(ROOT / 'config/distros/debion', folder)
            data = yaml.safe_load((folder / 'distro.yaml').read_text())
            self.assertEqual(len(branding.load(folder)['slides']), len(data['slides']))
            for change, message in [
                (lambda d: d.update(slides=d['slides'][:4]), 'at least 5'),
                (lambda d: d.update(colors={'accent': 'green'}), 'colors.accent'),
                (lambda d: d.update(colors={'acent': '#123456'}), 'not a theme color'),
                (lambda d: d.update(theme='neon'), 'Unknown theme'),
                (lambda d: d.update({'bootloader-name': 'Educação OS'}), 'plain ASCII word'),
                (lambda d: d.update(debian='sid'), 'Debian base'),
                (lambda d: d.pop('debian'), 'Debian base'),
                (lambda d: d['slides'][0].update(image='../escape.svg'), 'inside'),
                (lambda d: d['welcome'].update(image='slides/missing.png'), 'not found'),
                (lambda d: d['sound'].update(volume=3), 'volume')]:
                broken = json.loads(json.dumps(data))
                change(broken)
                (folder / 'distro.yaml').write_text(yaml.safe_dump(broken))
                with self.assertRaisesRegex(branding.BrandingError, message):
                    branding.load(folder)
            data['sound']['file'] = ''
            (folder / 'distro.yaml').write_text(yaml.safe_dump(data))
            self.assertEqual(branding.load(folder)['sound']['file'], '')
            # A video from an older distro.yaml is ignored with a note, not an error.
            data['welcome']['video'] = 'media/welcome.webm'
            (folder / 'distro.yaml').write_text(yaml.safe_dump(data))
            loaded = branding.load(folder)
            self.assertNotIn('video', loaded['welcome'])
            self.assertTrue(any('welcome.video' in w for w in branding.media_warnings(folder, loaded)))

    def test_themes(self):
        branding = self.branding()
        themes = sorted(p.stem for p in branding.THEMES.glob('*.yaml'))
        self.assertEqual(themes, ['soft-blue', 'warm-pastel'])
        used = set()
        for name in [*branding.THEMED, *branding.HEADERS.values()]:
            used |= set(branding.TOKEN.findall((ROOT / 'src/branding/corry' / name).read_text()))
        for name in themes:
            theme = branding.load_theme(name)
            self.assertEqual(set(theme['colors']), set(branding.THEME_COLORS), name)
            self.assertTrue(theme['font'], name)
            # Every token the sources use exists for every theme.
            values = branding.tokens({'theme-data': theme, 'colors': theme['colors']})
            self.assertEqual(used - set(values), set(), name)
            # Readable text: at least 4.5:1 for body text on the surfaces.
            def luminance(color):
                channel = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
                r, g, b = (channel(int(color[i:i + 2], 16) / 255) for i in (1, 3, 5))
                return 0.2126 * r + 0.7152 * g + 0.0722 * b
            def contrast(a, b):
                la, lb = sorted([luminance(a), luminance(b)], reverse=True)
                return (la + 0.05) / (lb + 0.05)
            colors = theme['colors']
            for text, background in [('text', 'surface'), ('text', 'page'), ('nav-text', 'nav'),
                                     ('warning-text', 'warning-bg'), ('danger-text', 'danger-bg')]:
                self.assertGreaterEqual(contrast(colors[text], colors[background]), 4.5, (name, text, background))
            self.assertGreaterEqual(contrast(colors['on-accent'], colors['accent-dark']), 3.0, name)
        with self.assertRaisesRegex(branding.BrandingError, 'unknown theme token'):
            branding.themed_text('color: "@nope@"', {}, 'test')

    def test_efi_directory_follows_grub_distributor(self):
        branding = self.branding()
        self.assertEqual(branding.efi_directory('DebION'), 'debion')
        self.assertEqual(branding.efi_directory('Edukasaun OS'), 'edukasaun')
        self.assertEqual(branding.efi_directory('Devuan GNU+Linux'), 'debian')
        self.assertEqual(branding.efi_directory(''), 'debian')

    def test_derived_accent_shades(self):
        branding = self.branding()
        for accent in ['#246452', '#2563eb', '#6445a4']:
            light, dark = branding.shade(accent, 1.45, 1.1), branding.shade(accent, 0.72)
            self.assertTrue(branding.COLOR.match(light) and branding.COLOR.match(dark), accent)
            luminance = lambda c: sum(int(c[i:i + 2], 16) for i in (1, 3, 5))
            self.assertGreater(luminance(light), luminance(accent))
            self.assertLess(luminance(dark), luminance(accent))
        # distro.yaml may set the shades itself.
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / 'mine'
            shutil.copytree(ROOT / 'config/distros/debion', folder)
            data = yaml.safe_load((folder / 'distro.yaml').read_text())
            theme = branding.load_theme(data['theme'])
            self.assertEqual(branding.load(folder)['colors'], theme['colors'])
            data['colors'] = {'accent': '#246452'}
            (folder / 'distro.yaml').write_text(yaml.safe_dump(data))
            colors = branding.load(folder)['colors']
            self.assertEqual(colors['accent-light'], branding.shade('#246452', 1.45, 1.1))
            self.assertEqual(colors['accent-dark'], branding.shade('#246452', 0.72))
            data['colors']['accent-light'] = '#abcdef'
            (folder / 'distro.yaml').write_text(yaml.safe_dump(data))
            self.assertEqual(branding.load(folder)['colors']['accent-light'], '#abcdef')
            data['colors']['accent-dark'] = 'dark'
            (folder / 'distro.yaml').write_text(yaml.safe_dump(data))
            with self.assertRaisesRegex(branding.BrandingError, 'accent-dark'):
                branding.load(folder)

    def test_media_size_advice(self):
        branding = self.branding()
        for distro in DISTROS:
            self.assertEqual(branding.media_warnings(ROOT / f'config/distros/{distro}',
                                                     branding.load(ROOT / f'config/distros/{distro}')), [], distro)
        with tempfile.TemporaryDirectory() as temp:
            # A wide banner as the logo, or a tiny PNG, is reported.
            folder = Path(temp) / 'wide'
            shutil.copytree(ROOT / 'config/distros/edukasaun', folder)
            (folder / 'banner.svg').write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 504 152"/>')
            (folder / 'tiny.png').write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00\x00\x00\rIHDR' + (64).to_bytes(4, 'big') * 2
                                              + b'\x08\x02\x00\x00\x00')
            data = yaml.safe_load((folder / 'distro.yaml').read_text())
            for logo, message in [('banner.svg', '504x152, not square'), ('tiny.png', 'at least 128x128')]:
                data['logo'] = logo
                (folder / 'distro.yaml').write_text(yaml.safe_dump(data))
                warnings = branding.media_warnings(folder, branding.load(folder))
                self.assertTrue(any(message in w for w in warnings), warnings)
        # As the warning says, such a logo is shrunk to fit its square tile, never stretched.
        for menu in ['sidebar-left.qml', 'sidebar-top.qml']:
            logo = [line for line in (ROOT / 'src/branding/corry' / menu).read_text().splitlines() if '.logo;' in line]
            self.assertEqual(len(logo), 1, menu)
            self.assertIn('fillMode: Image.PreserveAspectFit', logo[0], menu)
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / 'mine'
            shutil.copytree(ROOT / 'config/distros/debion', folder)
            square = folder / 'slides/photo.png'
            # A 800x800 PNG header is enough for the size check.
            square.write_bytes(b'\x89PNG\r\n\x1a\n' + b'\x00\x00\x00\rIHDR' + (800).to_bytes(4, 'big') * 2 + b'\x08\x02\x00\x00\x00')
            self.assertEqual(branding.image_size(square), (800, 800))
            data = yaml.safe_load((folder / 'distro.yaml').read_text())
            data['slides'][0]['image'] = 'photo.png'
            (folder / 'distro.yaml').write_text(yaml.safe_dump(data))
            warnings = branding.media_warnings(folder, branding.load(folder))
            self.assertTrue(any('not 16:9' in w for w in warnings), warnings)
            self.assertTrue(any('at least 1280x720' in w for w in warnings), warnings)
            self.assertEqual(branding.image_size(folder / 'slides/welcome.svg'), (800.0, 450.0))

    def test_slides_match_the_generator_and_show_the_logo(self):
        # The committed illustrations are exactly what tools/generate-default-media.py
        # draws; Edukasaun OS's welcome image shows its own logo on the screen.
        spec = importlib.util.spec_from_file_location('corry_media', ROOT / 'tools/generate-default-media.py')
        media = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(media)
        branding = self.branding()
        for distro in DISTROS:
            folder = ROOT / f'config/distros/{distro}'
            data = branding.load(folder)
            logo = folder / data['logo'] if data['logo'].endswith('.svg') else None
            self.assertEqual(bool(logo), distro == 'edukasaun')
            for index, (name, draw) in enumerate(media.ART.items()):
                mark, tone = data['colors'][f'mark-{index % 4 + 1}'], data['colors'][f'tone-{index % 4 + 1}']
                drawn = draw(mark, tone, logo=logo) if draw is media.welcome else draw(mark, tone)
                self.assertEqual((folder / 'slides' / name).read_text(), drawn, (distro, name))
        welcome = (ROOT / 'config/distros/edukasaun/slides/welcome.svg').read_text()
        self.assertIn('<circle cx="500" cy="500" r="500" fill="#1E88E5"', welcome)
        # The logo is the distribution's own, never labeled CC0 like Corry's artwork.
        self.assertTrue(welcome.startswith(media.LOGO_HEAD))
        self.assertTrue((ROOT / 'config/distros/debion/slides/welcome.svg').read_text().startswith(media.HEAD))
        self.assertIn('not covered by Corry', (ROOT / 'config/distros/edukasaun/logo.svg').read_text())
        copyright = (ROOT / 'debian/copyright').read_text()
        for stanza in ['Files: config/distros/edukasaun/logo.svg\n', 'Files: config/distros/edukasaun/slides/welcome.svg\n',
                       '\nLicense: Edukasaun-OS-logo\n']:
            self.assertIn(stanza, copyright)
        self.assertNotIn('<title>', welcome)
        self.assertNotIn('<svg', welcome.split('<svg', 2)[1][1:])  # no nested <svg> (Qt would not draw it)
        # The logo itself: square, the blue circle with the white figure.
        logo = (ROOT / 'config/distros/edukasaun/logo.svg').read_text()
        self.assertIn('viewBox="0 0 1000 1000"', logo)
        self.assertEqual(branding.image_size(ROOT / 'config/distros/edukasaun/logo.svg'), (1000.0, 1000.0))
        # Any SVG logo: a wide one is centered, sizes with units are read, ids are
        # prefixed, links keep the "xlink:href" Qt reads, and what the <svg>
        # element sets for all shapes stays.
        with tempfile.TemporaryDirectory() as temp:
            wide = Path(temp) / 'wide.svg'
            wide.write_text('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
                            'width="200mm" height="100mm" fill="none" stroke="#123456">'
                            '<defs><linearGradient id="g"><stop offset="0" stop-color="#fff"/></linearGradient>'
                            '<path id="p" d="M0 0h10"/></defs>'
                            '<rect width="200" height="100" fill="url(#g)"/><use xlink:href="#p"/></svg>')
            drawing = media.logo_drawing(wide, 340, 134, 120)
            self.assertTrue(drawing.startswith('<g transform="translate(340 164) scale(0.6)" fill="none" '
                                               'stroke="#123456">'), drawing)
            for part in ['id="logo-g"', 'id="logo-p"', 'fill="url(#logo-g)"', 'xlink:href="#logo-p"']:
                self.assertIn(part, drawing)
            media.ET.fromstring(media.welcome('#1E88E5', '#E3F2FD', logo=wide))  # well-formed XML

    def test_new_distro_tool(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp) / 'repo'
            for part in ['tools', 'config/distros/debion', 'config/themes']:
                shutil.copytree(ROOT / part, repo / part)
            subprocess.run([sys.executable, str(repo / 'tools/new-distro.py'), 'demo-os', 'Demo OS',
                            '--accent', '#123456', '--theme', 'warm-pastel', '--debian', 'stable', '--no-media'],
                           check=True, stdout=subprocess.PIPE)
            data = yaml.safe_load((repo / 'config/distros/demo-os/distro.yaml').read_text())
            self.assertEqual((data['name'], data['colors']['accent']), ('Demo OS', '#123456'))
            self.assertEqual((data['theme'], data['debian']), ('warm-pastel', 'stable'))
            self.assertEqual(data['bootloader-name'], 'Demo')
            self.assertEqual(data['slides'][0]['title'], 'Welcome to Demo OS')

    def test_debian_base_detection(self):
        script = ROOT / 'tools/debian-base.sh'

        def base(version, override=''):
            with tempfile.NamedTemporaryFile('w') as stub:
                stub.write(version)
                stub.flush()
                source = script.read_text().replace('/etc/debian_version', stub.name)
                return subprocess.run(['bash', '-c', source + '\ncorry_detect_base && echo "$corry_base"'],
                                      env={'PATH': '/usr/bin:/bin', 'CORRY_DEBIAN_BASE': override},
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(base('13.1\n').stdout.strip(), 'stable')
        self.assertEqual(base('forky/sid\n').stdout.strip(), 'testing')
        self.assertEqual(base('14.0\n').stdout.strip(), 'testing')
        self.assertNotEqual(base('12.9\n').returncode, 0)
        self.assertEqual(base('12.9\n', 'testing').stdout.strip(), 'testing')
        self.assertNotEqual(base('13\n', 'sid').returncode, 0)


class CleanupTests(unittest.TestCase):
    def test_cleanup_never_touches_live_root(self):
        fake = fake_calamares({'rootMountPoint': '/'})
        self.assertIsNotNone(load_module('corrycleanup', fake).run())

    def test_cleanup_purges_live_and_installer_packages(self):
        calls = []

        def call(args, *rest):
            calls.append(args)
            if args[0] == 'dpkg-query':
                return 0 if args[-1] in ('live-config', 'calamares', 'lvm2', 'cryptsetup-initramfs') else 1
            return 0
        with tempfile.TemporaryDirectory() as temp:
            fake = fake_calamares({'rootMountPoint': temp, 'username': 'hugo'}, {'liveUser': 'user'}, call)
            self.assertIsNone(load_module('corrycleanup', fake).run())
        self.assertIn(['dpkg', '--purge', 'live-config', 'calamares'], calls)
        self.assertFalse(any('autoremove' in args for args in calls))
        # What the system needs stays even if it came in only for Corry.
        marks = [args for args in calls if args[:2] == ['apt-mark', 'manual']]
        self.assertEqual(len(marks), 1)
        self.assertLess(calls.index(marks[0]), calls.index(['dpkg', '--purge', 'live-config', 'calamares']))
        self.assertIn(['userdel', '--', 'user'], calls)
        self.assertFalse(any('--remove' in args or '-r' in args for args in calls))

    def test_cleanup_never_fails_when_dpkg_refuses(self):
        # A live meta-package depends on live-config: dpkg refuses the set and that
        # one package, the others are purged one by one; the installation goes on.
        calls = []

        def call(args, *rest):
            calls.append(args)
            if args[0] == 'dpkg-query':
                return 0 if args[-1] in ('live-config', 'live-boot', 'calamares') else 1
            if args[:2] == ['dpkg', '--purge']:
                return 1 if 'live-config' in args else 0
            return 0
        with tempfile.TemporaryDirectory() as temp:
            fake = fake_calamares({'rootMountPoint': temp, 'username': 'hugo'}, {}, call)
            self.assertIsNone(load_module('corrycleanup', fake).run())
        self.assertIn(['dpkg', '--purge', 'live-boot'], calls)
        self.assertIn(['dpkg', '--purge', 'calamares'], calls)
        self.assertFalse(any('apt-get' in args for args in calls))
        self.assertTrue(any('live-config stay installed' in w for w in fake.log.warnings), fake.log.warnings)

    def test_cleanup_keeps_new_user_named_like_live_user(self):
        calls = []
        with tempfile.TemporaryDirectory() as temp:
            fake = fake_calamares({'rootMountPoint': temp, 'username': 'user'}, {'liveUser': 'user'},
                                  lambda args, *rest: calls.append(args) or (1 if args[0] == 'dpkg-query' else 0))
            self.assertIsNone(load_module('corrycleanup', fake).run())
        self.assertFalse(any(args[0] == 'userdel' for args in calls))

    def test_cleanup_removes_every_trace_of_corry(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            corry = ['usr/share/applications/corry-installer.desktop', 'etc/skel/Desktop/corry-installer.desktop',
                     'home/hugo/Desktop/corry-installer.desktop', 'usr/local/bin/install-debian',
                     'etc/calamares/settings.conf', 'etc/calamares/branding/corry/show.qml',
                     'usr/lib/x86_64-linux-gnu/libcalamares.so.3.3.15', 'usr/share/calamares/qml/x',
                     'usr/lib/corry/preflight.py', 'usr/bin/calamares', 'opt/live-only']
            keep = ['home/hugo/Desktop/notes.txt', 'usr/share/applications/firefox.desktop', 'usr/bin/bash']
            for relative in corry + keep:
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                (root / relative).write_text('x')
            (root / 'usr/lib/corry/manifest').write_text(
                '/usr/lib/x86_64-linux-gnu/libcalamares.so.3.3.15\n/usr/share/applications\n/etc/calamares\n')
            fake = fake_calamares({'rootMountPoint': temp, 'username': 'hugo'},
                                  {'liveUser': 'user', 'removeFiles': ['opt/live-only']},
                                  lambda args, *rest: 1 if args[0] in ('dpkg-query', 'id') else 0)
            self.assertIsNone(load_module('corrycleanup', fake).run())
            self.assertEqual([p for p in corry if (root / p).exists()], [])
            for directory in ['etc/calamares', 'usr/lib/corry', 'usr/share/calamares']:
                self.assertFalse((root / directory).exists(), directory)
            self.assertTrue(all((root / p).exists() for p in keep))
            self.assertTrue((root / 'usr/share/applications').is_dir())
            # An unsafe path is refused and reported; it never stops the installation.
            fake.job.configuration['removeFiles'] = ['../outside']
            self.assertIsNone(load_module('corrycleanup', fake).run())
            self.assertTrue(any('Unsafe path' in w for w in fake.log.warnings), fake.log.warnings)


class GrubTests(unittest.TestCase):
    def test_grub_package_selection_and_medium(self):
        fake = fake_calamares()
        grub = load_module('corrygrub', fake)
        self.assertEqual(grub.wanted('efi', 'amd64'), ('grub-efi-amd64', 'x86_64-efi'))
        self.assertEqual(grub.wanted('bios', 'amd64'), ('grub-pc', 'i386-pc'))
        self.assertEqual(grub.wanted('bios', 'arm64'), (None, None))
        # 32-bit UEFI firmware with a 64-bit CPU: GRUB's i386-efi platform.
        self.assertEqual(grub.wanted('efi', 'amd64', '32'), ('grub-efi-ia32', 'i386-efi'))
        self.assertEqual(grub.wanted('efi', 'amd64', '64'), ('grub-efi-amd64', 'x86_64-efi'))
        self.assertIsNotNone(grub.run())  # No target mounted.
        with tempfile.TemporaryDirectory() as temp:
            medium = Path(temp) / 'medium'
            (medium / 'pool/main/g/grub2').mkdir(parents=True)
            (medium / 'dists/trixie').mkdir(parents=True)
            self.assertEqual(grub.medium_sources(medium, 'grub-pc'), [])
            (medium / 'pool/main/g/grub2/grub-pc_2.12-9_amd64.deb').write_text('')
            (medium / 'dists/trixie/Release').write_text('Suite: stable\nComponents: main non-free-firmware\n')
            (medium / 'dists/stable').symlink_to('trixie')
            self.assertEqual(grub.medium_sources(medium, 'grub-pc'),
                             ['deb [trusted=yes] file:/media/corry-medium trixie main non-free-firmware'])
            target = Path(temp) / 'target'
            (target / 'var/lib/dpkg').mkdir(parents=True)
            (target / 'var/lib/dpkg/status').write_text(
                'Package: grub-pc\nStatus: deinstall ok config-files\n\nPackage: grub-pc-bin\nStatus: install ok installed\n')
            self.assertFalse(grub.installed(target, 'grub-pc'))
            self.assertTrue(grub.installed(target, 'grub-pc-bin'))
            (Path(temp) / 'empty/pool').mkdir(parents=True)
            values = {'rootMountPoint': str(target), 'firmwareType': 'bios'}
            fake.globalstorage.value = values.get
            fake.job.configuration = {'medium': str(Path(temp) / 'empty')}
            arch = types.SimpleNamespace(stdout='amd64\n', returncode=0)
            with patch.object(grub.subprocess, 'run', return_value=arch), patch.object(grub, 'online', return_value=False):
                self.assertIsNotNone(grub.run())  # No package, no GRUB files: stop.
                (target / 'usr/lib/grub/i386-pc').mkdir(parents=True)
                self.assertIsNone(grub.run())  # GRUB files present: warn and continue.
            self.assertIn('grub-pc', fake.log.warnings[-1])
            # Online fallback uses the target's own sources.
            calls = []
            fake.utils.target_env_call = lambda args: calls.append(args) or 0
            (target / 'etc').mkdir()
            (target / 'etc/resolv.conf').symlink_to('../run/systemd/resolve/stub-resolv.conf')
            with patch.object(grub.subprocess, 'run', return_value=arch), patch.object(grub, 'online', return_value=True), \
                    patch.object(grub.shutil, 'copyfile', side_effect=lambda src, dst: Path(dst).write_text('nameserver 1.1.1.1\n')):
                self.assertIsNone(grub.run())
            self.assertEqual(calls[-1][-1], 'grub-pc')
            self.assertTrue((target / 'etc/resolv.conf').is_symlink())
            # UEFI: signed GRUB and shim for Secure Boot, best effort.
            values['firmwareType'] = 'efi'
            calls.clear()
            with patch.object(grub.subprocess, 'run', return_value=arch), patch.object(grub, 'online', return_value=True), \
                    patch.object(grub.shutil, 'copyfile', side_effect=lambda src, dst: Path(dst).write_text('x')):
                self.assertIsNone(grub.run())
            installed_packages = [c[-1] for c in calls if 'install' in c]
            self.assertEqual(installed_packages, ['grub-efi-amd64', 'shim-signed', 'grub-efi-amd64-signed'])
            # If they cannot be installed, the installation still continues.
            fake.utils.target_env_call = lambda args: 1 if 'shim-signed' in args else 0
            with patch.object(grub.subprocess, 'run', return_value=arch), patch.object(grub, 'online', return_value=True), \
                    patch.object(grub.shutil, 'copyfile', side_effect=lambda src, dst: Path(dst).write_text('x')):
                self.assertIsNone(grub.run())
            self.assertIn('Secure Boot', fake.log.warnings[-1])


class UpdateTests(unittest.TestCase):
    def run_update(self, online, failing=()):
        calls = []

        self.timeouts = {}

        def call(args, stdin='', timeout=0):
            calls.append(args[2:])
            self.timeouts[' '.join(args[2:5])] = timeout
            return 1 if any(word in args for word in failing) else 0
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'etc').mkdir()
            (root / 'etc/resolv.conf').write_text('# target\n')
            fake = fake_calamares({'rootMountPoint': temp}, {'upgrade': 'safe'}, call)
            update = load_module('corryupdate', fake)
            with patch.object(update, 'online', return_value=online):
                self.assertIsNone(update.run())
            # Temporary files are always restored.
            self.assertFalse((root / 'usr/sbin/policy-rc.d').exists())
            self.assertEqual((root / 'etc/resolv.conf').read_text(), '# target\n')
        return calls, fake.log.warnings

    def test_offline_only_repairs_locally(self):
        calls, warnings = self.run_update(False)
        self.assertEqual(calls[0], ['dpkg', '--configure', '-a'])
        self.assertIn('--no-download', calls[1])
        self.assertFalse(any(c[:2] == ['apt-get', 'update'] for c in calls))
        self.assertEqual(warnings, [])

    def test_online_repairs_and_updates(self):
        calls, warnings = self.run_update(True)
        commands = [c[:2] for c in calls]
        self.assertIn(['apt-get', 'update'], commands)
        self.assertIn(['apt-get', '--fix-broken'], commands)
        # Downloaded first (safe to interrupt), then installed without a time limit.
        download = next(c for c in calls if '--download-only' in c)
        install = next(c for c in calls if '--no-download' in c and 'upgrade' in c)
        self.assertIn('upgrade', download)
        self.assertLess(calls.index(download), calls.index(install))
        # dpkg is never killed half-way: no time limit once packages are installed.
        self.assertEqual(self.timeouts[' '.join(install[:3])], 0)
        self.assertGreater(self.timeouts[' '.join(download[:3])], 0)
        self.assertFalse(any('full-upgrade' in c for c in calls))

    def test_network_problems_never_fail_installation(self):
        calls, warnings = self.run_update(True, failing=('update',))
        self.assertFalse(any('upgrade' in c for c in calls))
        self.assertTrue(warnings)


class BootLoaderTests(unittest.TestCase):
    """Corry 1.1 installs GRUB, Debian's default boot loader, on every computer."""

    def test_bios_install_gets_grub_in_the_mbr(self):
        # The partition module always sets efiSystemPartition, also on BIOS. The
        # bootloader module must still run grub-install --target=i386-pc for the
        # disk (found by the e2e test: a BIOS installation had no boot loader).
        calls = []
        values = {'firmwareType': 'bios', 'efiSystemPartition': '/boot/efi', 'rootMountPoint': '/tmp/target',
                  'bootLoader': {'installPath': '/dev/sda'},
                  'partitions': [{'device': '/dev/sda1', 'fs': 'ext4', 'mountPoint': '/', 'uuid': 'root-uuid'}],
                  'branding': {'bootloaderEntryName': 'Edukasaun'}}
        configuration = yaml.safe_load((PROFILE / 'modules/bootloader.conf').read_text())
        fake = fake_calamares(values, configuration, lambda args, *rest: calls.append(list(args)) or 0)
        module = load_module('bootloader', fake)
        module.check_target_env_call = lambda args, *rest: calls.append(list(args)) or 0
        with patch.object(module, 'run_grub_mkconfig', lambda *args: None):
            module.prepare_bootloader('bios', False)
        installs = [c for c in calls if c and c[0].endswith('grub-install')]
        self.assertEqual(len(installs), 1, calls)
        self.assertIn('--target=i386-pc', installs[0])
        self.assertEqual(installs[0][-1], '/dev/sda')
        self.assertFalse(any('Cannot install BIOS bootloader' in w for w in fake.log.warnings), fake.log.warnings)

    def test_uefi_install_puts_shim_on_the_removable_path_and_survives_full_nvram(self):
        configuration = yaml.safe_load((PROFILE / 'modules/bootloader.conf').read_text())
        configuration['efiBootloaderId'] = 'edukasaun'
        for shim in (True, False):
            with tempfile.TemporaryDirectory() as root:
                ids = Path(root) / 'boot/efi/EFI/edukasaun'
                ids.mkdir(parents=True)
                for name in ['grubx64.efi', 'grub.cfg'] + (['shimx64.efi', 'mmx64.efi'] if shim else []):
                    (ids / name).write_text(name)
                calls = []

                def call(args, *rest):
                    calls.append(list(args))
                    # The firmware refuses the first boot entry (full NVRAM).
                    if args[0].endswith('grub-install') and '--no-nvram' not in args:
                        raise subprocess.CalledProcessError(1, args)
                    return 0
                values = {'firmwareType': 'efi', 'efiSystemPartition': '/boot/efi', 'rootMountPoint': root,
                          'partitions': [{'device': '/dev/sda2', 'fs': 'btrfs', 'mountPoint': '/', 'uuid': 'root-uuid'},
                                         {'device': '/dev/sda1', 'fs': 'fat32', 'mountPoint': '/boot/efi', 'uuid': 'E'}]}
                fake = fake_calamares(values, configuration, call)
                module = load_module('bootloader', fake)
                module.check_target_env_call = call
                with patch.object(module, 'run_grub_mkconfig', lambda *args: None), \
                        patch.object(module, 'get_grub_efi_parameters', lambda: ('x86_64-efi', 'grubx64.efi', 'BOOTX64.EFI')):
                    module.install_grub('/boot/efi', 'efi', False)
                installs = [c for c in calls if c[0].endswith('grub-install')]
                self.assertEqual([c[-1] for c in installs], ['--force', '--no-nvram'], calls)
                self.assertIn('--bootloader-id=edukasaun', installs[0])
                self.assertTrue(any('without an NVRAM entry' in w for w in fake.log.warnings), fake.log.warnings)
                removable = Path(root) / 'boot/efi/EFI/boot'
                # With shim-signed, shim starts first (Secure Boot); otherwise GRUB itself.
                self.assertEqual((removable / 'BOOTX64.EFI').read_text(), 'shimx64.efi' if shim else 'grubx64.efi')
                expected = ['BOOTX64.EFI', 'grub.cfg', 'grubx64.efi', 'mmx64.efi'] if shim else ['BOOTX64.EFI']
                self.assertEqual(sorted(p.name for p in removable.iterdir()), expected)

    def test_grub_modules_never_skip(self):
        # 1.0 let another boot loader replace GRUB; 1.1 always installs GRUB.
        for name in ['grubcfg', 'bootloader', 'corrygrub']:
            text = (ROOT / f'src/modules/{name}/main.py').read_text()
            self.assertNotIn('corrySystem', text, name)
            self.assertNotIn('corry_other_bootloader', text, name)


class PreflightTests(unittest.TestCase):
    def preflight(self):
        spec = importlib.util.spec_from_file_location('preflight', ROOT / 'tools/preflight.py')
        preflight = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(preflight)
        return preflight

    def test_exit_codes_are_distinct_and_documented(self):
        launcher = (ROOT / 'tools/corry-installer').read_text()
        self.assertIn('exit 2', launcher)   # preflight failed
        self.assertIn('exit 4', launcher)   # engine missing
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp)
            (config / 'modules').mkdir()
            (config / 'settings.conf').write_text('branding: corry\n')
            (config / 'modules/unpackfs.conf').write_text('unpack:\n- source: /missing/corry.squashfs\n')
            result = subprocess.run([sys.executable, str(ROOT / 'tools/preflight.py'), '--config', temp],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn('Corry cannot start', result.stderr)
        development = (ROOT / 'docs/CORRY-DEVELOPMENT.md').read_text()
        for code in ['| 0 |', '| 1 |', '| 2 |', '| 4 |', '| 78 |', '| 87 |', '| 126, 127 |']:
            self.assertIn(code, development)
        # The engine's own codes (src/calamares/main.cpp): invalid settings, already running.
        engine = (ROOT / 'src/calamares/main.cpp').read_text()
        self.assertIn('return 78;', engine)
        self.assertIn('return 87;', engine)
        # A captive portal or proxy that answers without HTTP counts as offline,
        # it never stops the check with a traceback.
        preflight = self.preflight()
        with patch.object(preflight.urllib.request, 'urlopen', side_effect=http.client.BadStatusLine('portal')):
            self.assertFalse(preflight.online('http://deb.debian.org/debian/'))

    def test_logs_are_kept_in_tmp_corry(self):
        # The launcher saves a failed preflight check; corry-session saves the log
        # of an engine that crashed. Both go to /tmp/Corry (here CORRY_LOG_DIR).
        with tempfile.TemporaryDirectory() as temp:
            temp = Path(temp)
            logs, stubs = temp / 'Corry', temp / 'stubs'
            stubs.mkdir()
            (stubs / 'preflight.py').write_text('import sys\nprint("Live system image not found", file=sys.stderr)\nsys.exit(2)\n')
            launcher = (ROOT / 'tools/corry-installer').read_text() \
                .replace('/usr/lib/corry/preflight.py', str(stubs / 'preflight.py')).replace('-x /usr/bin/calamares', '-x /bin/sh')
            result = subprocess.run(['bash', '-c', launcher, 'corry-installer'], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, env={'PATH': '/usr/bin:/bin', 'CORRY_LOG_DIR': str(logs), 'HOME': temp})
            self.assertEqual(result.returncode, 2)
            self.assertIn('Live system image not found', (logs / 'preflight-error.log').read_text())

            session_log = temp / 'cache/calamares/session.log'
            session_log.parent.mkdir(parents=True)
            session_log.write_text('12:00:01 [6]: unpackfs ...\n12:00:02 [1]: something broke\n')
            # 87: a second start while Corry runs, not a crash.
            for code, crashed in [(0, False), (87, False), (139, True)]:
                (stubs / 'engine').write_text(f'#!/bin/sh\nexit {code}\n')
                (stubs / 'engine').chmod(0o755)
                session = (ROOT / 'tools/corry-session').read_text().replace('/usr/bin/calamares', str(stubs / 'engine'))
                result = subprocess.run(['sh', '-c', session, 'corry-session'], stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, text=True,
                                        env={'PATH': '/usr/bin:/bin', 'CORRY_LOG_DIR': str(logs),
                                             'XDG_CACHE_HOME': str(temp / 'cache')})
                self.assertEqual(result.returncode, code)
                crashes = sorted(logs.glob('crash-*.log'))
                self.assertEqual(bool(crashes), crashed)
            text = crashes[0].read_text()
            self.assertIn('stopped unexpectedly (exit code 139)', text)
            self.assertIn('something broke', text)
            self.assertEqual(crashes[0].stat().st_mode & 0o777, 0o600)
            self.assertIn(str(crashes[0]), result.stderr)

    def test_preflight_missing_image(self):
        preflight = self.preflight()
        with tempfile.TemporaryDirectory() as temp:
            config = Path(temp)
            (config / 'modules').mkdir()
            (config / 'settings.conf').write_text('branding: corry\n')
            (config / 'modules/unpackfs.conf').write_text('unpack:\n- source: /missing/corry.squashfs\n')
            with patch.object(preflight.shutil, 'which', return_value='/usr/bin/tool') as probe:
                errors = preflight.check(config)
            self.assertTrue(all('/usr/sbin' in call.kwargs['path'] for call in probe.call_args_list))
            self.assertEqual(errors, ['Live system image not found: /missing/corry.squashfs'])

    @unittest.skipUnless(shutil.which('mksquashfs') and shutil.which('unsquashfs'), 'squashfs-tools not installed')
    def test_preflight_checks_image_contents(self):
        preflight = self.preflight()
        with tempfile.TemporaryDirectory() as temp:
            tree = Path(temp) / 'tree'
            for relative in ['boot/vmlinuz-6.12.0-1-amd64', 'usr/sbin/update-initramfs', 'usr/sbin/grub-install',
                             'usr/lib/grub/x86_64-efi/grub.efi']:
                (tree / relative).parent.mkdir(parents=True, exist_ok=True)
                (tree / relative).write_text('x')
            image = str(Path(temp) / 'filesystem.squashfs')
            subprocess.run(['mksquashfs', str(tree), image, '-quiet', '-noappend'], check=True, stdout=subprocess.DEVNULL)
            self.assertEqual(preflight.missing_from_image(image, True, 'amd64'), [])
            missing = preflight.missing_from_image(image, False, 'amd64')
            self.assertEqual(len(missing), 1)
            self.assertIn('i386-pc', missing[0])
            # A Debian live image without GRUB (as Debian ships them): fine when the
            # ISO's package pool or the internet can provide it, an error otherwise.
            bare = Path(temp) / 'bare'
            for relative in ['boot/vmlinuz-6.12.0-1-amd64', 'usr/sbin/update-initramfs']:
                (bare / relative).parent.mkdir(parents=True, exist_ok=True)
                (bare / relative).write_text('x')
            medium = Path(temp) / 'medium'
            bare_image = str(medium / 'live/filesystem.squashfs')
            (medium / 'live').mkdir(parents=True)
            subprocess.run(['mksquashfs', str(bare), bare_image, '-quiet', '-noappend'], check=True,
                           stdout=subprocess.DEVNULL)
            config = Path(temp) / 'config'
            (config / 'modules').mkdir(parents=True)
            (config / 'modules/corrygrub.conf').write_text(f'medium: {medium}\n')
            errors = preflight.boot_problems(bare_image, config, True, 'amd64', has_internet=False)
            self.assertEqual(len(errors), 1)
            self.assertIn('grub-efi-amd64', errors[0])
            self.assertIn('Connect to the internet', errors[0])
            self.assertEqual(preflight.boot_problems(bare_image, config, True, 'amd64', has_internet=True), [])
            (medium / 'dists/forky').mkdir(parents=True)
            (medium / 'dists/forky/Release').write_text('Suite: testing\n')
            (medium / 'pool/main/g/grub2').mkdir(parents=True)
            (medium / 'pool/main/g/grub2/grub-efi-amd64_2.12-9_amd64.deb').write_text('')
            self.assertEqual(preflight.boot_problems(bare_image, config, True, 'amd64', has_internet=False), [])
            # Still required in the image: a kernel and initramfs-tools.
            (bare / 'boot/vmlinuz-6.12.0-1-amd64').unlink()
            subprocess.run(['mksquashfs', str(bare), bare_image, '-quiet', '-noappend'], check=True,
                           stdout=subprocess.DEVNULL)
            errors = preflight.boot_problems(bare_image, config, True, 'amd64', has_internet=True)
            self.assertEqual(len(errors), 1)
            self.assertIn('Linux kernel', errors[0])


if __name__ == '__main__':
    unittest.main()
