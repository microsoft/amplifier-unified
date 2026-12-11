"""Exercise the installer with synthetic downloads and isolated user files."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import pytest

SCRIPT=Path(__file__).parents[1]/'scripts/install.sh'
# Remote tags as Git lists them: not in version order, with names that are not stable releases.
GIT_TAGS=('if [ "${1:-}" = ls-remote ]; then\n'
          '  if [ "${FIXTURE_TAGS:-}" = fail ] || { [ "${FIXTURE_TAGS:-}" = restricted ] && [ "${AMPLIFIER_GITHUB_ACCESS:-}" != anonymous ]; }; then\n'
          '    printf "%040d\\trefs/tags/%s\\n" 1 v9.9.9\n'
          '    exit 128\n'
          '  fi\n'
          '  printf "%040d\\trefs/tags/%s\\n" 1 v0.9.200 2 v0.20.99 3 v0.20.101 4 nightly 5 v0.21.0-rc1 6 v0.20.102 7 v0.20.100 8 v0.20.1010x\n'
          'fi\nexit 0\n')
# Both Git and the later installer/launcher see this policy. Only a failed
# public tag lookup may temporarily change it in a child process.
POLICY_CHECK = '''
if [ "${AMPLIFIER_GITHUB_ACCESS:-}" = anonymous ]; then
  test "$GIT_CONFIG_GLOBAL" = /dev/null
  test "${GH_TOKEN:-}" = ""
  test "${GIT_ASKPASS:-}" = ""
  test "$GIT_CONFIG_COUNT" = 4
  test "$GIT_CONFIG_KEY_0" = credential.helper
  test "$GIT_CONFIG_VALUE_0" = ""
  test "$GIT_CONFIG_KEY_1" = http.extraHeader
  test "$GIT_CONFIG_VALUE_1" = ""
else
  test "$AMPLIFIER_GITHUB_ACCESS" = auto
  test "$GIT_CONFIG_GLOBAL" = "$HOME/.gitconfig"
  test "$GH_TOKEN" = synthetic-token
  test "$GIT_ASKPASS" = "$HOME/synthetic-askpass"
  test "$GIT_CONFIG_COUNT" = 2
  test "$GIT_CONFIG_KEY_0" = url.ssh://git@github.com/.insteadOf
  test "$GIT_CONFIG_VALUE_0" = https://github.com/
  test "$GIT_CONFIG_KEY_1" = http.extraHeader
  test "$GIT_CONFIG_VALUE_1" = 'Authorization: synthetic'
fi
'''


def test_a_pull_request_check_runs_this_file():
    # Pull-request checks name their test files one by one. The script's name
    # below `paths:` only starts a workflow; only a pytest command runs a file.
    import yaml
    workflow = yaml.load((SCRIPT.parents[1]/'.github/workflows/work-workflows.yml').read_text(), Loader=yaml.BaseLoader)
    assert workflow['on']['pull_request'] == ''
    assert any('scripts/integration_checks.py fast-check' in step.get('run', '')
               for step in workflow['jobs']['integration']['steps'])
    from scripts.integration_checks import python_commands
    assert any('pytest' in command and 'tests/test_installer_script.py' in command
               for command, _ in python_commands('full'))


def test_installer_version_message_separates_shell_expansion_from_unicode():
    installer = SCRIPT.read_text(encoding='utf-8')
    assert 'echo "Installing Amplifier $version…"' not in installer


@pytest.mark.parametrize('helper', ['path', 'new', 'standard', 'legacy'])
@pytest.mark.parametrize('anonymous', [False, True])
@pytest.mark.parametrize('verbose,bad_checksum',[(False,False),(True,False),(False,True)])
def test_installer_checks_release_keeps_cli_and_uses_canonical_launcher(tmp_path,verbose,bad_checksum,anonymous,helper):
    _installer_case(tmp_path, verbose=verbose, bad_checksum=bad_checksum, anonymous=anonymous, helper=helper)


def _installer_case(tmp_path, *, verbose=False, bad_checksum=False, anonymous=False,
                    helper='path', tags='', version=None, legacy_entry=False):
    home=tmp_path/'user';home.mkdir()
    cli=home/'.amplifier'/'settings.yaml';cli.parent.mkdir();cli.write_text('working-cli: keep-me\n')
    gitconfig=home/'.gitconfig';gitconfig.write_text('[credential]\n\thelper = synthetic-helper\n')
    bin=tmp_path/'bin';bin.mkdir()
    downloads=tmp_path/'downloads';downloads.mkdir()
    wheel='amplifier_unified-0.20.101-py3-none-any.whl'
    (downloads/wheel).write_bytes(b'synthetic wheel')
    digest='0'*64 if bad_checksum else hashlib.sha256(b'synthetic wheel').hexdigest()
    (downloads/'SHA256SUMS').write_text(digest+'  '+wheel+'\n')
    def executable(name,text):
        path=bin/name;path.write_text('#!/bin/bash\nset -eu\n'+text);path.chmod(0o755)
    executable('id','echo 1000\n')
    # GitHub's "latest" marker names an earlier compatibility release, so the
    # installer must not read it. The newest tag, 0.20.102, has no public files yet.
    executable('curl','if [ \"$1\" = --version ]; then exit 0; fi\nurl=""; dest=""\nwhile [ "$#" -gt 0 ]; do case "$1" in https:*) url="$1"; shift;; -o) dest="$2"; shift 2;; *) shift;; esac; done\necho "$url" >> "$FIXTURE_URLS"\ncase "$url" in */releases/latest) exit 97;; */download/v0.20.102/*) exit 22;; esac\ncp "$FIXTURE_DOWNLOADS/${url##*/}" "$dest"\n')
    executable('uv',POLICY_CHECK+'test "$AMPLIFIER_GITHUB_ACCESS" = "$FIXTURE_ACCESS"\ncase "$1 ${2:-}" in\n "--version ") echo uv-fixture;;\n "python install") echo verbose-python-setup;;\n "run --no-project") shift 5; exec "$FIXTURE_PYTHON" "$@";;\n "tool install") echo installed >> "$FIXTURE_EVENTS";;\n "tool dir") if [ "${3:-}" = --bin ]; then echo "$FIXTURE_BIN"; else echo "$FIXTURE_TOOLS"; fi;;\n *) exit 3;;\nesac\n')
    executable('git','if [ "${1:-}" = ls-remote ]; then\n'+POLICY_CHECK+
               'echo "$AMPLIFIER_GITHUB_ACCESS" >> "$FIXTURE_GIT_EVENTS"\nfi\n'+GIT_TAGS)
    executable('amplifier', 'echo foreign-command-ran >> "$FIXTURE_EVENTS"; exit 91\n')
    tools = tmp_path / 'tools'
    installed_bin = tools / 'amplifier-unified/bin'
    installed_bin.mkdir(parents=True)
    launcher = installed_bin / ('amplifier-unified' if legacy_entry else 'amplifier')
    launcher.write_text('#!/bin/bash\nset -eu\ncommand -v uv >/dev/null\nuv --version >/dev/null\n'
                        'echo "launcher $*" >> "$FIXTURE_EVENTS"\necho "Open: http://127.0.0.1:18941"\n')
    launcher.chmod(0o755)
    if helper != 'path':
        target = downloads/'uv' if helper == 'new' else home/('.cargo/bin/uv' if helper == 'legacy' else '.local/bin/uv')
        target.parent.mkdir(parents=True,exist_ok=True)
        (bin/'uv').rename(target)
    (downloads/'install.sh').write_text('mkdir -p "$UV_INSTALL_DIR"\ncp "$FIXTURE_DOWNLOADS/uv" "$UV_INSTALL_DIR/uv"\n')
    events=tmp_path/'events'
    env={**os.environ,'HOME':str(home),'PATH':str(bin)+':/usr/bin:/bin','TMPDIR':str(tmp_path),
         'AMPLIFIER_GITHUB_ACCESS':'auto', 'FIXTURE_ACCESS':'anonymous' if anonymous else 'auto',
         'GIT_CONFIG_GLOBAL':str(gitconfig), 'GIT_CONFIG_SYSTEM':'/dev/null', 'GIT_ASKPASS':str(home/'synthetic-askpass'),
         'GIT_CONFIG_COUNT':'2', 'GIT_CONFIG_KEY_0':'url.ssh://git@github.com/.insteadOf', 'GIT_CONFIG_VALUE_0':'https://github.com/',
         'GIT_CONFIG_KEY_1':'http.extraHeader', 'GIT_CONFIG_VALUE_1':'Authorization: synthetic',
         'FIXTURE_TOOLS':str(tools), 'FIXTURE_TAGS':tags, 'FIXTURE_GIT_EVENTS':str(tmp_path/'git-events'),
         'GH_TOKEN':'synthetic-token', 'FIXTURE_DOWNLOADS':str(downloads),'FIXTURE_PYTHON':sys.executable,'FIXTURE_BIN':str(bin),'FIXTURE_EVENTS':str(events),
         'FIXTURE_URLS':str(tmp_path/'urls')}
    result=subprocess.run(['bash',str(SCRIPT),'--no-open',*(['--verbose'] if verbose else []), *(['--anonymous'] if anonymous else []), *(['--version',version] if version else [])],env=env,text=True,capture_output=True)
    assert cli.read_text()=='working-cli: keep-me\n'
    assert gitconfig.read_text()=='[credential]\n\thelper = synthetic-helper\n'
    git_events=tmp_path/'git-events'
    lookups=git_events.read_text().splitlines() if git_events.exists() else []
    assert lookups == ([] if version else ['anonymous'] if anonymous else ['auto', 'anonymous'] if tags else ['auto'])
    if tags == 'fail' and not version:
        assert result.returncode == 1
        assert 'Could not determine the latest stable release.' in result.stderr
        assert not events.exists()
        assert not (tmp_path/'urls').exists()  # Failed partial tag output is discarded.
        assert not list(tmp_path.glob('amplifier-install.*'))
        return
    if bad_checksum:
        assert result.returncode!=0
        assert not events.exists()
        assert 'Installation stopped' in result.stderr
    else:
        assert result.returncode==0,result.stderr
        assert events.read_text()=='installed\nlauncher --no-open\n'
        assert 'Installing Amplifier 0.20.101...' in result.stdout
        assert 'Open: http://127.0.0.1:18941' in result.stdout
        assert f'Launch again: {launcher}' in result.stdout
        assert ('verbose-python-setup' in result.stdout)==verbose
    releases=[url.split('/releases/',1)[1] for url in (tmp_path/'urls').read_text().splitlines() if '/releases/' in url]
    # Highest stable tag first, then the next one that is published; never the marker.
    if version:
        assert releases == ['download/v0.20.101/'+wheel, 'download/v0.20.101/SHA256SUMS']
    else:
        assert releases[:2]==['download/v0.20.102/SHA256SUMS','download/v0.20.101/SHA256SUMS']
        assert all(name.startswith('download/v0.20.101/') for name in releases[1:])
    assert 'latest' not in releases
    assert not list(tmp_path.glob('amplifier-install.*'))


@pytest.mark.parametrize('anonymous', [False, True])
@pytest.mark.parametrize('tags', ['restricted', 'fail'])
def test_public_tag_lookup_recovers_once_without_changing_installer_policy(tmp_path, anonymous, tags):
    _installer_case(tmp_path, anonymous=anonymous, tags=tags)


def test_explicit_version_does_not_look_up_public_tags(tmp_path):
    _installer_case(tmp_path, tags='fail', version='0.20.101')


@pytest.mark.parametrize('platform', ['Linux', 'Darwin'])
@pytest.mark.parametrize('missing', [('curl',), ('git',), ('curl', 'git')])
def test_prerequisites_are_grouped_and_platform_specific(tmp_path, platform, missing):
    bin = tmp_path / 'bin'; bin.mkdir()
    # A restricted PATH proves absence rather than relying on the test host.
    for name in ('uname', 'id', 'curl', 'git', 'apt-get'):
        if name in missing:
            continue
        body = {'uname': f'echo {platform}', 'id': 'echo 1000'}.get(name, 'exit 0')
        tool = bin / name; tool.write_text('#!/bin/sh\n' + body + '\n'); tool.chmod(0o755)
    result = subprocess.run(['/bin/bash', str(SCRIPT)], text=True, capture_output=True,
                            env={**os.environ, 'HOME': str(tmp_path), 'PATH': str(bin)})
    assert result.returncode == 1
    assert 'needs: ' + ' '.join(missing) in result.stderr
    assert ('xcode-select' in result.stderr) == (platform == 'Darwin')
    assert ('apt-get install -y curl git ca-certificates' in result.stderr) == (platform == 'Linux')
    assert 'normal user, without sudo' in result.stderr


@pytest.mark.parametrize('tags', ['fail', 'unpublished'])
def test_latest_needs_a_stable_tag_with_published_checksums(tmp_path, tags):
    bin = tmp_path / 'bin'; bin.mkdir()
    events = tmp_path / 'events'
    stubs = {'id': 'echo 1000', 'uv': 'echo ran >> "$FIXTURE_EVENTS"', 'git': GIT_TAGS,
             # No release has public checksums; the "latest" marker is never an answer.
             'curl': 'if [ "$1" = --version ]; then exit 0; fi\necho "$*" >> "$FIXTURE_EVENTS.urls"\nexit 22'}
    for name, body in stubs.items():
        tool = bin / name; tool.write_text('#!/bin/bash\nset -eu\n' + body + '\n'); tool.chmod(0o755)
    home = tmp_path / 'user'; home.mkdir()
    result = subprocess.run(['bash', str(SCRIPT), '--no-open'], text=True, capture_output=True,
                            env={**os.environ, 'HOME': str(home), 'PATH': str(bin) + ':/usr/bin:/bin', 'TMPDIR': str(tmp_path),
                                 'FIXTURE_EVENTS': str(events), 'FIXTURE_TAGS': tags})
    assert result.returncode == 1
    assert 'Could not determine the latest stable release.' in result.stderr
    assert 'Installing Amplifier' not in result.stdout
    # Only the helper's version check ran; nothing was downloaded or installed.
    assert events.read_text() == 'ran\n'
    urls = Path(str(events) + '.urls')
    probed = urls.read_text() if urls.exists() else ''
    assert '/releases/latest' not in probed
    # At most the five highest stable tags are tried, highest first.
    assert [line.split('/download/', 1)[1].split('/', 1)[0] for line in probed.splitlines()] == (
        [] if tags == 'fail' else ['v0.20.102', 'v0.20.101', 'v0.20.100', 'v0.20.99', 'v0.9.200'])
    assert not list(tmp_path.glob('amplifier-install.*'))


def test_explicit_old_release_uses_its_owned_legacy_entry_not_other_cli(tmp_path):
    _installer_case(tmp_path, version='0.20.101', legacy_entry=True)
