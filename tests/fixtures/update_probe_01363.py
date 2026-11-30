import json,os,sys
facts={"ok":False,"stage":"imports","isolated":bool(sys.flags.isolated),"pythonVersion":"%s.%s.%s"%sys.version_info[:3]}
try:
 from pathlib import Path
 extras=sys.argv[1:]
 assert len(extras)==len(set(extras)) and all(extra in {"native-desktop","tui","managed-browser","decisions-openai","decisions-azure","decisions-jev","decisions-local"} for extra in extras)
 import amplifier_web
 from amplifier_web import __version__
 from amplifier_web.server import create_app
 facts["version"]=__version__
 facts["stage"]="package"
 p=Path(amplifier_web.__file__).resolve().parent
 facts["packageInEnvironment"]=p.is_relative_to(Path(sys.prefix).resolve())
 assert facts["packageInEnvironment"]
 facts["stage"]="assets"
 facts["frontendPresent"]=(p/"static/index.html").is_file()
 assert facts["frontendPresent"]
 from amplifier_ui_use.browser import observation_for
 assert callable(observation_for)
 facts["stage"]="login"
 if sys.platform=="win32":
  from amplifier_web.browser_entry import current_owner_sid
  facts["loginAvailable"]=bool(current_owner_sid())
 else:
  import pam
  facts["loginAvailable"]=callable(pam.authenticate)
 assert facts["loginAvailable"]
 if "native-desktop" in extras:
  facts["stage"]="capabilities"
  from amplifier_module_tool_computer_use import foreground
  assert Path(foreground.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
  assert callable(foreground.local_observer) and issubclass(foreground.ForegroundUnavailable,RuntimeError)
 if "tui" in extras:
  import os
  from amplifier_tui.connected import main
  from amplifier_tui.launcher import executable
  facts["stage"]="terminal"
  binary=executable(None)
  assert callable(main) and binary.is_relative_to(Path(sys.prefix).resolve())
  assert binary.is_file() and os.access(binary,os.X_OK)
 if "managed-browser" in extras:
  from playwright.sync_api import sync_playwright
  with sync_playwright() as driver:
   binary=Path(driver.chromium.executable_path)
   assert binary.is_file() and os.access(binary,os.X_OK)
 for extra,module in {"decisions-openai":"amplifier_module_provider_openai.decisions", "decisions-azure":"amplifier_module_provider_azure_openai.decisions", "decisions-jev":"amplifier_module_provider_jev.catalog", "decisions-local":"amplifier_module_provider_local_decisions.catalog"}.items():
  if extra in extras:
   import importlib
   catalog=importlib.import_module(module).catalog()
   assert catalog["schema_version"]==2 and callable(catalog["validate"])
 facts["stage"]="worker-imports"
 import subprocess,tempfile
 worker_probe = """
import importlib.metadata,importlib.util,sys
from pathlib import Path
from types import SimpleNamespace
package=Path(sys.argv[1])
spec=importlib.util.spec_from_file_location("candidate_bootstrap",package/"runtime_bootstrap.py")
bootstrap=importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
paths=list(sys.path)
web=bootstrap.bootstrap_app_package()
assert bootstrap.bootstrap_app_package() is web
from amplifier_web.collaboration_input import checkpoint_anchors,admit,steer
from amplifier_operations.coordination import fingerprint
import amplifier_operations
assert checkpoint_anchors([],SimpleNamespace(generation=None))==[]
assert callable(admit) and callable(steer) and callable(fingerprint)
assert Path(web.__file__).resolve()==package/"__init__.py"
assert Path(amplifier_operations.__file__).resolve()==package.parent/"amplifier_operations/__init__.py"
assert sys.path==paths and str(package.parent) not in sys.path
assert importlib.util.find_spec("pam") is None
try:
 importlib.metadata.distribution("amplifier-unified")
except importlib.metadata.PackageNotFoundError:
 pass
else:
 raise AssertionError("Host distribution metadata is visible to the worker")
"""
 # A host import can pass while a separately prepared worker cannot load the
 # app's own sibling packages. Use this installed candidate, outside its root,
 # without host site-packages, environment paths, or user-site metadata.
 with tempfile.TemporaryDirectory() as cwd:
  result=subprocess.run([sys.executable,"-I","-S","-c",worker_probe,str(p)],
                        cwd=cwd,capture_output=True,text=True,timeout=15,
                        creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
 assert result.returncode==0
 facts["workerImportsAvailable"]=True
 facts.update(ok=True,stage="complete")
except Exception as error:
 name=type(error).__name__
 facts["errorType"]=name if name in {"AssertionError","ImportError","ModuleNotFoundError","FileNotFoundError","PermissionError","OSError","RuntimeError","ValueError"} else "Exception"
print("AMPLIFIER_UPDATE_PROBE="+json.dumps(facts),flush=True)
if not facts["ok"]:raise SystemExit(1)
