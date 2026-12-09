"""One process-cold Explorer launch and warm reopen on an owned Windows desktop.

The caller owns the disposable desktop, verified shortcut/native inventory and a
trusted running local host. This helper never starts the native exe itself. It
uses Windows input and reads Windows accessibility; it is not a generic input
bridge. A failed or interrupted input is never replayed. Native preferences and
WebView2 data are left for disposal of the guest, not recursively deleted here.
Normal installation registration may already have created native preferences;
process-cold entry does not assert an empty WebView2 profile or cache.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import subprocess
import tempfile


SCOPE = {
    "preparedTrustedHost": True,
    "currentHostedAccount": True,
    "standardUserQualified": False,
    "draftPreservationQualified": False,
    "noReloadQualified": False,
    "modelQualified": False,
    "uiAuthenticationQualified": False,
    "entryTemperature": "process-cold",
    "freshWebViewProfileQualified": False,
    "visiblePageWitness": "workspace-and-document-accessible-names",
}
ENTRY_INPUTS = tuple(f"{phase}-{step}" for phase in ("cold", "warm") for step in (
    "open-explorer", "address-bar", "folder-text", "open-folder", "select-shortcut", "activate-shortcut"))
CLEANUP_SCOPE = ["normal-native-quit", "native-process-absence"]

# Fixed program; paths/data are JSON, never interpolated PowerShell. All input
# passes Act, which saves the proposed action before its last identity check.
# Cold360/warm240 allow the supported launcher/registration/host entry deadlines;
# Explorer/folder and queued-input settlement have their own short ceilings.
# All observations share890s inside the outer900s bound; expiration never
# permits repeating an input or guessing that its outcome failed.
HEADER = r'''
param([Parameter(Mandatory=$true)][string]$Receipt)
$ErrorActionPreference = 'Stop'
'''
DIAGNOSTICS = r'''
$script:diagnosticSent=$false
$script:startupStage='starting'
function Diagnostic($record,[string]$stage) {
  if($script:diagnosticSent) { return }
  $script:diagnosticSent=$true
  try {
    $exception=$record.Exception
    $chain=@()
    for($i=0;$i -le 2;$i++) {
      $kind=$exception.GetType().Name
      if($kind -cnotin @('ArgumentException','COMException','IOException','UnauthorizedAccessException',
          'InvalidOperationException','PSSecurityException','ParseException','RuntimeException',
          'MethodInvocationException','TypeInitializationException','Win32Exception',
          'CommandNotFoundException','CmdletInvocationException','ActionPreferenceStopException',
          'ParameterBindingException','ParameterBindingValidationException','ParentContainsErrorRecordException')) { $kind='Other' }
      $chain+=@($kind)
      if($i -eq 2 -or $null -eq $exception.InnerException) { break }
      $exception=$exception.InnerException
    }
    $facts=@{schema=1;stage=$stage;errorType=$kind;hresult=[int]$exception.HResult}
    if($chain.Count -gt 1) { $facts.wrapperTypes=@($chain[0..($chain.Count-2)]) }
    if($exception -is [System.ComponentModel.Win32Exception] -and $exception.NativeErrorCode -ge 0) {
      $facts.nativeErrorCode=[int]$exception.NativeErrorCode
    }
    [Console]::Out.WriteLine('NATIVE_ENTRY_DIAGNOSTIC='+($facts | ConvertTo-Json -Compress))
  } catch {} # Optional fixed diagnostics never replace the original failure.
}
'''
PERSISTENCE = r'''
function Save {
  try {
    $temp=$Receipt+'.writing'
    [IO.File]::WriteAllText($temp,($r | ConvertTo-Json -Depth 12),[Text.UTF8Encoding]::new($false))
    # Pass an actual CLR null backup path, not PowerShell's empty-string conversion.
    [IO.File]::Replace($temp,$Receipt,[System.Management.Automation.Language.NullString]::Value)
  } catch { Diagnostic $_ 'writing-receipt'; throw }
}
function Stage([string]$name) { $r.stage=$name; Save }
'''
STARTUP = r'''
$budget=[Diagnostics.Stopwatch]::StartNew()
$script:startupStage='loading-assemblies'
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,WindowsBase
$script:startupStage='compiling-input'
Add-Type -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
public static class EntryInput {
  [StructLayout(LayoutKind.Sequential)] public struct Point { public int X,Y; }
  [StructLayout(LayoutKind.Sequential)] public struct Mouse {
    public int X,Y; public uint Data,Flags,Time; public UIntPtr Extra;
  }
  [StructLayout(LayoutKind.Sequential)] public struct Key {
    public ushort Vk,Scan; public uint Flags,Time; public UIntPtr Extra;
  }
  [StructLayout(LayoutKind.Explicit)] public struct Body {
    [FieldOffset(0)] public Mouse Mouse; [FieldOffset(0)] public Key Key;
  }
  [StructLayout(LayoutKind.Sequential)] public struct Input { public uint Type; public Body Body; }
  [DllImport("user32.dll",SetLastError=true)] public static extern uint SendInput(uint n, Input[] inputs, int size);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
  [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(Point p);
  [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr hwnd,uint flags);
  [DllImport("user32.dll")] public static extern int GetSystemMetrics(int n);
  [DllImport("user32.dll")] public static extern short GetAsyncKeyState(int key);
  [DllImport("user32.dll",SetLastError=true)] public static extern IntPtr OpenInputDesktop(uint flags,bool inherit,uint access);
  [DllImport("user32.dll")] public static extern bool CloseDesktop(IntPtr desktop);
  [DllImport("user32.dll",SetLastError=true)] public static extern IntPtr GetThreadDesktop(uint thread);
  [DllImport("user32.dll",SetLastError=true)] public static extern IntPtr GetProcessWindowStation();
  [DllImport("user32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
  static extern bool GetUserObjectInformation(IntPtr h,int index,StringBuilder text,uint length,out uint needed);
  [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
  [DllImport("kernel32.dll",SetLastError=true)] static extern IntPtr OpenProcess(uint access,bool inherit,uint pid);
  [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
  [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
  static extern bool QueryFullProcessImageName(IntPtr handle,uint flags,StringBuilder path,ref uint length);
  [DllImport("kernel32.dll",SetLastError=true)]
  static extern bool GetProcessTimes(IntPtr handle,out long created,out long exited,out long kernel,out long user);
  public static string Name(IntPtr h) {
    var text=new StringBuilder(512); uint needed;
    if(h==IntPtr.Zero || !GetUserObjectInformation(h,2,text,1024,out needed))
      throw new System.ComponentModel.Win32Exception();
    return text.ToString();
  }
  // Capture a failed handle lookup's error in managed code immediately, before
  // returning to PowerShell or making another native observation.
  static IntPtr Handle(IntPtr h) {
    if(h==IntPtr.Zero) throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
    return h;
  }
  public static IntPtr InputDesktop() { return Handle(OpenInputDesktop(0,false,1)); }
  public static string ThreadDesktopName() { return Name(Handle(GetThreadDesktop(GetCurrentThreadId()))); }
  public static string StationName() { return Name(Handle(GetProcessWindowStation())); }
  public static string[] Identity(uint pid) {
    var h=OpenProcess(0x1000,false,pid);
    if(h==IntPtr.Zero) throw new System.ComponentModel.Win32Exception();
    try {
      var path=new StringBuilder(32768); uint length=32768; long start,end,kernel,user;
      if(!QueryFullProcessImageName(h,0,path,ref length) || !GetProcessTimes(h,out start,out end,out kernel,out user))
        throw new System.ComponentModel.Win32Exception();
      return new[]{path.ToString(),start.ToString(System.Globalization.CultureInfo.InvariantCulture)};
    } finally { CloseHandle(h); }
  }
  static Input K(ushort vk,ushort scan,uint flags) {
    var x=new Input(); x.Type=1; x.Body.Key=new Key{Vk=vk,Scan=scan,Flags=flags}; return x;
  }
  public static Input[] Chord(ushort[] keys) {
    var a=new List<Input>(); foreach(var k in keys) a.Add(K(k,0,0));
    for(int i=keys.Length-1;i>=0;i--) a.Add(K(keys[i],0,2)); return a.ToArray();
  }
  public static Input[] Text(string text) {
    var a=new List<Input>(); foreach(char c in text) { a.Add(K(0,c,4)); a.Add(K(0,c,6)); } return a.ToArray();
  }
  public static Input[] Click(int x,int y) {
    int left=GetSystemMetrics(76),top=GetSystemMetrics(77),width=GetSystemMetrics(78),height=GetSystemMetrics(79);
    if(width<2 || height<2 || x<left || y<top || x>=left+width || y>=top+height)
      throw new InvalidOperationException();
    var move=new Input(); move.Body.Mouse=new Mouse{X=(int)((long)(x-left)*65535/(width-1)),Y=(int)((long)(y-top)*65535/(height-1)),Flags=0xC001};
    var down=new Input(); down.Body.Mouse=new Mouse{Flags=2};
    var up=new Input(); up.Body.Mouse=new Mouse{Flags=4}; return new[]{move,down,up};
  }
}
'@
$script:startupStage='reading-receipt'
$r = Get-Content -LiteralPath $Receipt -Raw -Encoding UTF8 | ConvertFrom-Json
$script:reason = 'unexpected-observation-error'
$script:native = $null
$script:window = $null
$script:quitAttempted = $false
$script:coldStarted = 0
$script:warmStarted = 0
$script:explorers = @()
$script:startupStage='profile-path'
$nativeProfile = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Microsoft\Amplifier for Windows'
$script:startupStage='automation-root'
$root = [Windows.Automation.AutomationElement]::RootElement
$script:startupStage='automation-conditions'
$all = [Windows.Automation.Condition]::TrueCondition
$children = [Windows.Automation.TreeScope]::Children
$descendants = [Windows.Automation.TreeScope]::Descendants
$script:startupStage='entry-body'
'''

OBSERVATIONS = r'''
function Refuse([string]$why) { $script:reason=$why; throw [InvalidOperationException]::new($why) }
function Need($yes,[string]$why) { if (!$yes) { Refuse $why } }
function SamePath([string]$a,[string]$b) { [string]::Equals($a,$b,[StringComparison]::OrdinalIgnoreCase) }
function Desktop {
  $script:startupStage='desktop-session'
  Need ($budget.Elapsed.TotalSeconds -lt 890) 'entry-budget-exhausted'
  Need ((Get-Process -Id $PID).SessionId -eq $script:expectedSession -and $script:expectedSession -gt 0) 'wrong-session'
  $script:startupStage='desktop-open'
  $inputDesktop=[EntryInput]::InputDesktop()
  try {
    $script:startupStage='desktop-input-name'
    Need ([EntryInput]::Name($inputDesktop) -ceq 'Default') 'input-desktop-not-default'
    $script:startupStage='desktop-thread-name'
    Need ([EntryInput]::ThreadDesktopName() -ceq 'Default') 'thread-desktop-not-default'
    $script:startupStage='desktop-station-name'
    Need ([EntryInput]::StationName() -ceq 'WinSta0') 'not-interactive-window-station'
  } finally { if($inputDesktop -ne [IntPtr]::Zero) { [void][EntryInput]::CloseDesktop($inputDesktop) } }
}
function Identity([int]$id) {
  $script:startupStage='process-session'
  $process=Get-Process -Id $id -ErrorAction Stop
  Need ($process.SessionId -eq $script:expectedSession) 'process-session-changed'
  $script:startupStage='process-image'
  $identity=[EntryInput]::Identity($id)
  @{pid=$id; session=$process.SessionId; image=$identity[0]; started=$identity[1]}
}
function SameIdentity($a,$b) {
  $a.pid -eq $b.pid -and $a.session -eq $b.session -and $a.started -ceq $b.started -and (SamePath $a.image $b.image)
}
function Foreground {
  $script:startupStage='foreground-window'
  $hwnd=[EntryInput]::GetForegroundWindow(); [uint32]$id=0
  Need ($hwnd -ne [IntPtr]::Zero) 'no-foreground-window'
  $script:startupStage='foreground-process'
  [void][EntryInput]::GetWindowThreadProcessId($hwnd,[ref]$id)
  $value=Identity $id; $value.hwnd=$hwnd.ToInt64(); $value
}
function PrepareShell {
  $script:startupStage='shell-create'
  $script:shell=New-Object -ComObject Shell.Application
}
function ShellWindows {
  $script:startupStage='shell-windows'
  @($shell.Windows() | ForEach-Object {[long]$_.HWND})
}
function BoundFiles {
  $script:startupStage='bound-files'
  foreach($item in @(@($r.binding.shortcut,$r.binding.shortcutSha256,'shortcut'),
                     @($r.binding.executable,$r.binding.executableSha256,'executable'))) {
    $script:startupStage='bound-'+$item[2]+'-read'
    $stream=[IO.File]::OpenRead($item[0])
    try {
      $sha=[Security.Cryptography.SHA256]::Create()
      try { $result=$sha.ComputeHash($stream) }
      finally { $sha.Dispose() }
    } finally { $stream.Dispose() }
    $script:startupStage='bound-'+$item[2]+'-result'
    $hash=-join ($result | ForEach-Object {$_.ToString('x2')})
    $script:startupStage='bound-'+$item[2]+'-compare'
    Need ($hash -ceq $item[1]) 'bound-file-changed'
  }
}
'''

ENTRY = r'''
$script:expectedSession=$r.binding.session
function HashText([string]$value) {
  $sha=[Security.Cryptography.SHA256]::Create()
  try { -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($value)) | ForEach-Object {$_.ToString('x2')}) }
  finally { $sha.Dispose() }
}
function NativeProcesses {
  $script:startupStage='native-processes'
  foreach($p in @(Get-Process -Name ([IO.Path]::GetFileNameWithoutExtension($r.binding.executable)) -ErrorAction SilentlyContinue)) {
    if($p.SessionId -eq $r.binding.session) {
      try { $identity=Identity $p.Id }
      catch {
        # The normal registration/forwarder can exit between enumeration and
        # inspection. Confirm absence; never swallow a live-process refusal.
        if($null -eq (Get-Process -Id $p.Id -ErrorAction SilentlyContinue)) { continue }
        throw
      }
      Need (SamePath $identity.image $r.binding.executable) 'another-native-image-in-session'
      $identity
    }
  }
}
function Act([string]$name,$expected,[EntryInput+Input[]]$inputs) {
  Desktop
  Need (SameIdentity (Foreground) $expected) 'foreground-process-changed'
  Need ((Foreground).hwnd -eq $expected.hwnd) 'foreground-window-changed'
  foreach($key in @(1,2,4,16,17,18,91,92)) { Need (([EntryInput]::GetAsyncKeyState($key) -band 0x8000) -eq 0) 'input-already-held' }
  $event=[pscustomobject]@{stage=$name; status='planned'; atUtc=[DateTime]::UtcNow.ToString('o'); foregroundPid=$expected.pid; foregroundStart=$expected.started; foregroundHwnd=$expected.hwnd; count=$inputs.Length}
  $r.inputs=@($r.inputs)+@($event); Stage $name
  Desktop
  $now=Foreground
  Need ((SameIdentity $now $expected) -and $now.hwnd -eq $expected.hwnd) 'foreground-changed-before-input'
  foreach($key in @(1,2,4,16,17,18,91,92)) { Need (([EntryInput]::GetAsyncKeyState($key) -band 0x8000) -eq 0) 'input-became-held' }
  if($name -in @('cold-open-explorer','cold-activate-shortcut')) {
    Need (@(NativeProcesses).Count -eq 0) 'native-app-appeared-before-input'
    [void](Registration $false)
  }
  if($name -ceq 'cold-activate-shortcut') { $script:coldStarted=[DateTime]::UtcNow.ToFileTimeUtc() }
  if($name -ceq 'warm-activate-shortcut') { $script:warmStarted=[DateTime]::UtcNow.ToFileTimeUtc() }
  $sent=[EntryInput]::SendInput($inputs.Length,$inputs,[Runtime.InteropServices.Marshal]::SizeOf([type][EntryInput+Input]))
  $event.status=if($sent -eq $inputs.Length){'sent'}else{'unknown'}; Save
  Need ($sent -eq $inputs.Length) 'input-partially-delivered'
}
function Wait([string]$stage,[int]$seconds,[scriptblock]$observe) {
  Stage $stage
  $watch=[Diagnostics.Stopwatch]::StartNew()
  do {
    Desktop
    $value=& $observe
    if($null -ne $value) { return $value }
    Start-Sleep -Milliseconds 250
  } while($watch.Elapsed.TotalSeconds -lt $seconds)
  Refuse ($stage+'-timeout')
}
function Visible($element) {
  $c=$element.Current; !$c.IsOffscreen -and $c.IsEnabled -and $c.BoundingRectangle.Width -gt 0 -and $c.BoundingRectangle.Height -gt 0
}
function Named($element,[string]$name,$type) {
  @($element.FindAll($descendants,$all) | Where-Object {
    $_.Current.Name -ceq $name -and $_.Current.ControlType -eq $type -and (Visible $_)
  })
}
function Click([string]$stage,$element,$expected) {
  Need (Visible $element) 'input-element-not-visible'
  $point=[Windows.Point]::new()
  Need ($element.TryGetClickablePoint([ref]$point)) 'input-element-has-no-clickable-point'
  $p=[EntryInput+Point]::new(); $p.X=[int]$point.X; $p.Y=[int]$point.Y
  $hit=[EntryInput]::WindowFromPoint($p); [uint32]$id=0
  [void][EntryInput]::GetWindowThreadProcessId($hit,[ref]$id)
  Need (SameIdentity (Identity $id) $expected) 'click-covered-by-another-process'
  Act $stage $expected ([EntryInput]::Click($p.X,$p.Y))
}
function ExplorerWindow($hwnd) {
  $matches=@($shell.Windows() | Where-Object {[long]$_.HWND -eq $hwnd})
  Need ($matches.Count -le 1) 'ambiguous-explorer-window'
  if($matches.Count -eq 1) { return $matches[0] }
  $null
}
function Launch([string]$phase) {
  BoundFiles
  if($phase -ceq 'cold') { Need (@(NativeProcesses).Count -eq 0) 'native-app-already-running'; [void](Registration $false) }
  else { Need ((SameIdentity (Foreground) $script:native) -and (Foreground).hwnd -eq $script:window.hwnd) 'warm-native-not-foreground' }
  $before=@(ShellWindows)
  Act ($phase+'-open-explorer') (Foreground) ([EntryInput]::Chord(@(91,69)))
  $explorer=Wait ($phase+'-explorer') 30 {
    $f=Foreground
    if(!(SamePath $f.image (Join-Path $env:WINDIR 'explorer.exe'))) { return $null }
    Need ($f.hwnd -notin $before) 'explorer-reused-unowned-window'
    $view=ExplorerWindow $f.hwnd
    if($null -ne $view) { return $f }
    $null
  }
  $script:explorers+=@($explorer)
  Act ($phase+'-address-bar') $explorer ([EntryInput]::Chord(@(17,76)))
  $focus=Wait ($phase+'-address-focused') 10 {
    Need ((Foreground).hwnd -eq $explorer.hwnd) 'explorer-lost-foreground'
    $candidate=[Windows.Automation.AutomationElement]::FocusedElement
    if($candidate.Current.ControlType -eq [Windows.Automation.ControlType]::Edit -and $candidate.Current.ProcessId -eq $explorer.pid) { return $candidate }
    $null
  }
  $folder=[IO.Path]::GetDirectoryName($r.binding.shortcut)
  Act ($phase+'-folder-text') $explorer ([EntryInput]::Text($folder))
  $pattern=$focus.GetCurrentPattern([Windows.Automation.ValuePattern]::Pattern)
  [void](Wait ($phase+'-address-value') 10 {
    Need ((Foreground).hwnd -eq $explorer.hwnd) 'explorer-lost-foreground'
    if(SamePath $pattern.Current.Value $folder) { return $true }
    $null
  })
  Act ($phase+'-open-folder') $explorer ([EntryInput]::Chord(@(13)))
  $view=Wait ($phase+'-folder') 30 {
    Need ((Foreground).hwnd -eq $explorer.hwnd) 'explorer-lost-foreground'
    $v=ExplorerWindow $explorer.hwnd
    if($null -ne $v -and (SamePath $v.Document.Folder.Self.Path $folder)) { return $v }
    $null
  }
  $item=$view.Document.Folder.ParseName([IO.Path]::GetFileName($r.binding.shortcut))
  Need ($null -ne $item -and (SamePath $item.Path $r.binding.shortcut)) 'explorer-shortcut-differs'
  $element=[Windows.Automation.AutomationElement]::FromHandle([IntPtr]$explorer.hwnd)
  $items=@($element.FindAll($descendants,$all) | Where-Object {
    $_.Current.Name -ceq $item.Name -and $_.Current.ControlType -in @([Windows.Automation.ControlType]::ListItem,[Windows.Automation.ControlType]::DataItem) -and (Visible $_)
  })
  Need ($items.Count -eq 1) 'shortcut-item-not-unique-visible'
  Click ($phase+'-select-shortcut') $items[0] $explorer
  [void](Wait ($phase+'-shortcut-selected') 10 {
    Need ((Foreground).hwnd -eq $explorer.hwnd) 'explorer-lost-foreground'
    $selected=@($view.Document.SelectedItems())
    if($selected.Count -eq 1 -and (SamePath $selected[0].Path $r.binding.shortcut)) { return $true }
    $null
  })
  BoundFiles
  Act ($phase+'-activate-shortcut') $explorer ([EntryInput]::Chord(@(13)))
}
function Registration([bool]$waitForRegistration) {
  $script:startupStage='native-registration'
  # Supervised host startup may register the exact installed owner before this
  # process-cold entry. Preserve those settings; this is not a fresh-cache test.
  $preferences=Join-Path $nativeProfile 'preferences.json'
  if(!(Test-Path -LiteralPath $preferences)) {
    if(!$waitForRegistration) { Need (!(Test-Path -LiteralPath $nativeProfile)) 'native-registration-missing' }
    return $null
  }
  Need ((Get-Item -LiteralPath $preferences).Length -le 65536) 'native-preferences-too-large'
  $prefs=Get-Content -LiteralPath $preferences -Raw -Encoding UTF8 | ConvertFrom-Json
  $services=@($prefs.services)
  Need ($prefs.version -eq 1 -and $services.Count -eq 1 -and $prefs.localInstallation.registrationId -ceq $services[0].id) 'native-local-registration-ambiguous'
  Need (!$prefs.preferredId -or $prefs.preferredId -ceq $services[0].id) 'another-computer-selected'
  $desktopDirectory=[IO.Path]::GetDirectoryName($r.binding.executable)
  $binDirectory=[IO.Path]::GetDirectoryName($desktopDirectory)
  Need (([IO.Path]::GetFileName($desktopDirectory) -ieq 'desktop') -and ([IO.Path]::GetFileName($binDirectory) -ieq 'bin')) 'unexpected-native-install-layout'
  $installedRoot=[IO.Path]::GetDirectoryName($binDirectory)
  Need ((SamePath $prefs.localInstallation.root $installedRoot) -and (SamePath $prefs.localInstallation.launcher (Join-Path $binDirectory 'amplifier-unified.exe'))) 'native-installed-owner-differs'
  $origin=[Uri]$prefs.localInstallation.origin
  Need ($origin.IsAbsoluteUri -and $origin.Scheme -ceq 'https' -and !$origin.UserInfo -and $origin.AbsolutePath -ceq '/' -and !$origin.Query -and !$origin.Fragment) 'native-origin-not-https'
  Need ($origin.AbsoluteUri -ceq ([Uri]$services[0].address).AbsoluteUri) 'native-registration-origin-differs'
  $prefs
}
function Workspace {
  $processes=@(NativeProcesses)
  if($processes.Count -eq 0) { return $null }
  foreach($process in $processes) {
    if($null -ne $script:native -and (SameIdentity $process $script:native)) { continue }
    $since=if($script:warmStarted -gt 0){$script:warmStarted}else{$script:coldStarted}
    Need ([long]$process.started -ge $since) 'native-start-predates-input'
  }
  if($null -ne $script:native) {
    Need (@($processes | Where-Object {SameIdentity $_ $script:native}).Count -eq 1) 'native-process-replaced'
  }
  # The normal launcher synchronously registers this installation with a short-
  # lived native process before starting/forwarding the ordinary invocation.
  # Only a rendered workspace can choose the native process identity below.
  $prefs=Registration $true
  if($null -eq $prefs) { return $null }
  $services=@($prefs.services)
  $script:startupStage='entry-body'
  $name='Amplifier workspace on '+$services[0].label
  $windows=@($root.FindAll($children,$all) | Where-Object {$_.Current.ProcessId -in @($processes | ForEach-Object {$_.pid}) -and (Visible $_)})
  $matches=@()
  foreach($w in $windows) {
    $nodes=@($w.FindAll($descendants,$all))
    $errorTexts=@(
      "Windows does not trust this computer's certificate. Complete Amplifier setup on that computer, then reopen this window.",
      "Amplifier could not confirm sign-in. Close this window and reopen Amplifier. Your saved chats are kept.",
      "Amplifier could not open this computer. Check that it is running and its certificate is trusted.",
      "This workspace stopped responding. Close this window and reopen Amplifier. Other windows and saved chats are kept.",
      "Install Microsoft Edge WebView2 Runtime to open Amplifier on this PC.",
      "Amplifier could not open its workspace. Close this window and try again. Your saved sign-ins and chats are kept."
    )
    Need (@($nodes | Where-Object {$_.Current.ControlType -eq [Windows.Automation.ControlType]::Text -and $_.Current.Name -cin $errorTexts -and (Visible $_)}).Count -eq 0) 'native-workspace-reported-error'
    $workspaces=@($nodes | Where-Object {$_.Current.Name -ceq $name -and (Visible $_)})
    Need ($workspaces.Count -le 1) 'multiple-workspaces-in-window'
    if($workspaces.Count -eq 1) {
      $documents=@($workspaces[0].FindAll($descendants,$all) | Where-Object {$_.Current.ControlType -eq [Windows.Automation.ControlType]::Document -and (Visible $_)})
      Need ($documents.Count -le 1) 'multiple-visible-documents'
      if($documents.Count -eq 1 -and $documents[0].FindAll($children,$all).Count -gt 0) {
        $matches+=@(@{pid=$w.Current.ProcessId; hwnd=[long]$w.Current.NativeWindowHandle; workspaceNameSha256=(HashText $name); documentNameSha256=(HashText $documents[0].Current.Name)})
      }
    }
  }
  Need ($matches.Count -le 1) 'multiple-workspace-windows'
  if($matches.Count -ne 1) { return $null }
  $candidate=Identity $matches[0].pid
  if($null -eq $script:native) { $script:native=$candidate }
  Need (SameIdentity $candidate $script:native) 'workspace-process-replaced'
  if($processes.Count -ne 1) { return $null } # Wait for registration/forwarding to settle.
  $f=Foreground
  if(!(SameIdentity $f $script:native) -or $f.hwnd -ne $matches[0].hwnd) { return $null }
  $matches[0]
}
function OwnedElements([string]$name,$type) {
  $found=@()
  foreach($w in @($root.FindAll($children,$all) | Where-Object {$_.Current.ProcessId -eq $script:native.pid})) { $found+=@(Named $w $name $type) }
  $found
}
function Quit {
  $script:quitAttempted=$true
  Need (SameIdentity (Foreground) $script:native) 'quit-native-not-foreground'
  Act 'quit-open-menu' (Foreground) ([EntryInput]::Chord(@(121)))
  $item=Wait 'quit-menu' 10 {
    $found=@(OwnedElements 'Quit Amplifier' ([Windows.Automation.ControlType]::MenuItem))
    Need ($found.Count -le 1) 'quit-menu-ambiguous'
    if($found.Count -eq 1) { return $found[0] }
    $null
  }
  Need (SameIdentity (Foreground) $script:native) 'quit-menu-owner-changed'
  Click 'quit-command' $item (Foreground)
  $confirmation=Wait 'quit-confirmation' 10 {
    if(@(NativeProcesses).Count -eq 0) { return 'exited' }
    Need (SameIdentity (Identity $script:native.pid) $script:native) 'quit-process-replaced'
    $dialogs=@($root.FindAll($children,$all) | Where-Object {$_.Current.ProcessId -eq $script:native.pid -and $_.Current.Name -ceq 'Quit Amplifier' -and (Visible $_)})
    Need ($dialogs.Count -le 1) 'quit-dialog-ambiguous'
    if($dialogs.Count -eq 0) { return $null }
    $text=@(Named $dialogs[0] 'Quit Amplifier and stop its service on this PC? Active work will be interrupted; your chats stay saved. Other computers will keep running.' ([Windows.Automation.ControlType]::Text))
    Need ($text.Count -eq 1) 'unexpected-quit-confirmation'
    $yes=@($dialogs[0].FindAll($descendants,$all) | Where-Object {$_.Current.ControlType -eq [Windows.Automation.ControlType]::Button -and $_.Current.AutomationId -ceq '6' -and $_.Current.Name -in @('Yes','&Yes') -and (Visible $_)})
    Need ($yes.Count -eq 1) 'quit-yes-not-unique'
    $yes[0]
  }
  if($confirmation -isnot [string]) {
    Need (SameIdentity (Foreground) $script:native) 'quit-confirmation-owner-changed'
    Click 'quit-confirm-stop' $confirmation (Foreground)
  }
  [void](Wait 'quit-process-absence' 130 { if(@(NativeProcesses).Count -eq 0){return $true}; $null })
  $r.nativeQuitVerified=$true; Save
}
try {
  Stage 'preflight'
  Desktop; BoundFiles
  Need (@(NativeProcesses).Count -eq 0) 'native-app-already-running'
  [void](Registration $false)
  PrepareShell
  Launch 'cold'
  $cold=Wait 'cold-workspace' 360 { Workspace }
  $script:window=$cold
  $r.native=$script:native; $r.cold=$cold; Save
  Launch 'warm'
  $warm=Wait 'warm-workspace' 240 { Workspace }
  Need ($warm.hwnd -eq $cold.hwnd -and $warm.workspaceNameSha256 -ceq $cold.workspaceNameSha256 -and $warm.documentNameSha256 -ceq $cold.documentNameSha256) 'warm-visible-workspace-changed'
  $r.warm=$warm; $r.sameWindowAndAccessiblePage=$true; Save
  Quit
  BoundFiles
  $r.ok=$true; Stage 'complete'
} catch {
  Diagnostic $_ $script:startupStage
  $r.ok=$false; $r.failureKind=$script:reason; $r.failureStage=$r.stage
  $r.failureHResult=$_.Exception.HResult; Save
} finally {
  # No speculative refocus or second Quit after an uncertain input. A failure
  # with the exact workspace still foreground can use the normal Quit once.
  if(!$script:quitAttempted -and $null -ne $script:window -and !$r.nativeQuitVerified -and @($r.inputs | Where-Object {$_.status -cne 'sent'}).Count -eq 0) {
    try { Quit } catch { $r.cleanupFailureKind=$script:reason }
  }
  $r.nativeProfileRetainedForGuestTeardown=Test-Path -LiteralPath $nativeProfile
  $r.explorerWindowsRetainedForGuestTeardown=@($script:explorers | ForEach-Object {$_.hwnd})
  $r.cleanupQualified=$r.nativeQuitVerified
  Save
}
if(!$r.ok) { exit 1 }
'''
GUARDED_END = r'''
} catch { Diagnostic $_ $script:startupStage; exit 1 }
'''
SCRIPT = HEADER + DIAGNOSTICS + PERSISTENCE + '\ntry {\n' + STARTUP + OBSERVATIONS + ENTRY + GUARDED_END


OUTPUT_LIMIT = 4096
FAILURE_STAGES = {'starting', 'syntax', 'loading-assemblies', 'compiling-input', 'reading-receipt',
                  'profile-path', 'automation-root', 'automation-conditions', 'entry-body', 'writing-receipt',
                  'desktop-session', 'desktop-open', 'desktop-input-name', 'desktop-thread-name',
                  'desktop-station-name', 'process-session', 'process-image', 'foreground-window',
                  'foreground-process', 'shell-create', 'shell-windows', 'bound-files',
                  'bound-shortcut-read', 'bound-shortcut-result', 'bound-shortcut-compare',
                  'bound-executable-read', 'bound-executable-result', 'bound-executable-compare',
                  'native-processes', 'native-registration'}
ERROR_TYPES = {'ArgumentException', 'COMException', 'IOException', 'UnauthorizedAccessException',
               'InvalidOperationException', 'PSSecurityException', 'ParseException', 'RuntimeException',
               'MethodInvocationException', 'TypeInitializationException', 'Win32Exception', 'Other',
               'CommandNotFoundException', 'CmdletInvocationException', 'ActionPreferenceStopException',
               'ParameterBindingException', 'ParameterBindingValidationException', 'ParentContainsErrorRecordException'}
ERROR_CATEGORIES = {'SecurityError', 'ParserError', 'PermissionDenied', 'InvalidOperation', 'NotSpecified', 'unclassified'}


def _closed_diagnostics(value):
    """Only fixed facts; neither subprocess text nor arbitrary exception attrs."""
    if not isinstance(value, dict):
        return {}
    safe = {}
    for key in ('stdoutBytes', 'stderrBytes'):
        if type(value.get(key)) is int and 0 <= value[key] <= 2**63 - 1:
            safe[key] = value[key]
    for key in ('stdoutTruncated', 'stderrTruncated', 'timedOut'):
        if type(value.get(key)) is bool:
            safe[key] = value[key]
    if type(value.get('exitCode')) is int and -(2**31) <= value['exitCode'] <= 2**32 - 1:
        safe['exitCode'] = value['exitCode']
    if type(value.get('spawnErrno')) is int and 0 < value['spawnErrno'] <= 4096:
        safe['spawnErrno'] = value['spawnErrno']
    if isinstance(value.get('stderrCategory'), str) and value['stderrCategory'] in ERROR_CATEGORIES:
        safe['stderrCategory'] = value['stderrCategory']
    failure = value.get('failure')
    if (isinstance(failure, dict) and isinstance(failure.get('stage'), str)
            and failure['stage'] in FAILURE_STAGES and isinstance(failure.get('errorType'), str)
            and failure['errorType'] in ERROR_TYPES and type(failure.get('hresult')) is int
            and -(2**31) <= failure['hresult'] < 2**31):
        safe['failure'] = {key: failure[key] for key in ('stage', 'errorType', 'hresult')}
        wrappers = failure.get('wrapperTypes')
        if (isinstance(wrappers, list) and 1 <= len(wrappers) <= 2
                and all(isinstance(kind, str) and kind in ERROR_TYPES for kind in wrappers)):
            safe['failure']['wrapperTypes'] = list(wrappers)
        if (failure['errorType'] == 'Win32Exception' and type(failure.get('nativeErrorCode')) is int
                and 0 <= failure['nativeErrorCode'] < 2**31):
            safe['failure']['nativeErrorCode'] = failure['nativeErrorCode']
    return safe


class PreflightFailure(RuntimeError):
    def __init__(self, diagnostics):
        super().__init__('Native entry helper startup or receipt preflight did not complete')
        self._diagnostics = _closed_diagnostics(diagnostics)


def preflight_failure(error):
    return _closed_diagnostics(getattr(error, '_diagnostics', None)) if isinstance(error, PreflightFailure) else None


def _output_facts(stdout, stderr):
    """Read a bounded prefix from private transient files; export no raw text."""
    value, prefixes = {}, {}
    for name, stream in (('stdout', stdout), ('stderr', stderr)):
        size = stream.seek(0, os.SEEK_END)
        stream.seek(0)
        prefixes[name] = stream.read(OUTPUT_LIMIT)
        value[name + 'Bytes'] = size
        value[name + 'Truncated'] = size > OUTPUT_LIMIT
    records = []
    for line in prefixes['stdout'].splitlines():
        if not line.startswith(b'NATIVE_ENTRY_DIAGNOSTIC='):
            continue
        try:
            record = json.loads(line.split(b'=', 1)[1])
        except (ValueError, UnicodeError):
            continue
        if isinstance(record, dict) and type(record.get('schema')) is int and record['schema'] == 1:
            safe = _closed_diagnostics({'failure': record})
            if 'failure' in safe:
                records.append(safe['failure'])
    if len(records) == 1 and not value['stdoutTruncated']:
        value['failure'] = records[0]
    if value['stderrBytes']:
        match = re.search(rb'(?m)^\s*\+\s*CategoryInfo\s*:\s*(SecurityError|ParserError|PermissionDenied|InvalidOperation|NotSpecified)\b',
                          prefixes['stderr'])
        value['stderrCategory'] = match.group(1).decode('ascii') if match else 'unclassified'
    return _closed_diagnostics(value)


def _invoke(source, receipt, *, timeout, input=None):
    """Same file admission in preflight and real entry; never alter policy."""
    powershell = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
    with tempfile.TemporaryDirectory(prefix='native-entry-', dir=receipt.parent) as temporary:
        script = Path(temporary) / 'ordinary-entry.ps1'
        script.write_text(source, encoding='utf-8-sig')
        # File-backed output avoids unbounded pipe buffers. These owned files
        # close/delete before return; only finite, closed projections survive.
        with tempfile.TemporaryFile(dir=temporary) as stdout, tempfile.TemporaryFile(dir=temporary) as stderr:
            try:
                completed = subprocess.run(
                    [str(powershell), '-NoLogo', '-NoProfile', '-NonInteractive', '-STA',
                     '-File', str(script), '-Receipt', str(receipt)],
                    **({'stdin': subprocess.DEVNULL} if input is None else {'input': input}),
                    stdout=stdout, stderr=stderr, timeout=timeout, check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                try:
                    facts = _output_facts(stdout, stderr)
                except Exception:
                    facts = {}  # Optional diagnostics must not replace the original refusal.
                facts.update({'timedOut': True} if isinstance(error, subprocess.TimeoutExpired)
                             else {'spawnErrno': error.errno})
                error.entry_diagnostics = _closed_diagnostics(facts)
                raise
            try:
                facts = _output_facts(stdout, stderr)
            except Exception:
                facts = {}  # The original exit/receipt still determines the outcome.
            return completed.returncode, _closed_diagnostics({**facts, 'exitCode': completed.returncode})


def preflight() -> dict:
    """Exercise the same no-input observations before installing anything.

    Shared Desktop/Foreground/Shell readers observe the current signed-in session
    and Explorer window handles. The same BoundFiles check reads two owned benign
    files against independently computed Python hashes. No input, native
    activation or host observation occurs; installed files and native
    registration are not available yet.
    """
    if sys.platform != "win32":
        raise RuntimeError("Native entry helper compilation requires Windows")
    program = HEADER + DIAGNOSTICS + PERSISTENCE + r'''
try {
  $script:startupStage='syntax'
  $source=[Console]::In.ReadToEnd() | ConvertFrom-Json
  $tokens=$null; $errors=$null
  [void][Management.Automation.Language.Parser]::ParseInput($source.script,[ref]$tokens,[ref]$errors)
  if($errors.Count -ne 0) { throw [InvalidOperationException]::new() }
''' + STARTUP + OBSERVATIONS + r'''
$script:startupStage='desktop-session'
$script:expectedSession=(Get-Process -Id $PID).SessionId
Desktop
BoundFiles
[void](Foreground)
PrepareShell
[void](ShellWindows)
Stage 'startup-ready'
''' + GUARDED_END
    with tempfile.TemporaryDirectory(prefix='native-entry-preflight-') as temporary:
        receipt = Path(temporary) / 'startup.json'
        binding = {}
        for role, suffix, content in (
                ('shortcut', '.lnk', b'Native entry preflight shortcut: benign bytes only.\n'),
                ('executable', '.exe', b'Native entry preflight image: benign bytes only.\n')):
            path = Path(temporary) / ('preflight-' + role + suffix)
            path.write_bytes(content)
            path, digest = _file(path, suffix)
            binding[role], binding[role + 'Sha256'] = str(path), digest
        initial = {'schema': 1, 'stage': 'not-started', 'binding': binding,
                   'scriptSha256': hashlib.sha256(SCRIPT.encode()).hexdigest()}
        receipt.write_text(json.dumps(initial), encoding='utf-8')
        try:
            code, facts = _invoke(program, receipt, timeout=60, input=json.dumps({'script': SCRIPT}).encode())
        except (OSError, subprocess.TimeoutExpired) as error:
            raise PreflightFailure(getattr(error, 'entry_diagnostics', None)) from None
        try:
            if receipt.stat().st_size > 4096:
                raise ValueError('Oversized startup receipt')
            observed = json.loads(receipt.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            observed = None
        if code != 0 or 'failure' in facts or observed != {**initial, 'stage': 'startup-ready'}:
            raise PreflightFailure(facts)
    return {"ok": True, "scriptSha256": hashlib.sha256(SCRIPT.encode()).hexdigest(),
            "startupAndReceiptVerified": True, "desktopAndShellVerified": True,
            "fileBindingsVerified": True, "helperDiagnostics": facts,
            "scope": "syntax/startup/receipt/desktop/foreground/shell and owned-file hashes only; no input/install"}


def _file(path: Path, suffix: str) -> tuple[Path, str]:
    path = Path(path)
    if not path.is_absolute() or path.suffix.lower() != suffix:
        raise ValueError(f"Expected an absolute {suffix} path")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise ValueError("Expected an original regular file")
    if getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("Reparse inputs are not ordinary installed files")
    with path.open("rb") as source:
        return path, hashlib.file_digest(source, "sha256").hexdigest()


def _read(receipt: Path, binding: dict) -> dict:
    if receipt.stat().st_size > 65536:
        raise RuntimeError("Native entry receipt exceeds its finite bound")
    value = json.loads(receipt.read_text(encoding="utf-8-sig"))
    if (value.get("schema") != 1 or value.get("binding") != binding or value.get("scope") != SCOPE
            or value.get("cleanupScope") != CLEANUP_SCOPE
            or value.get("scriptSha256") != hashlib.sha256(SCRIPT.encode()).hexdigest()):
        raise RuntimeError("Native entry receipt binding changed")
    if value.get("ok") is True:
        cold, native, inputs = value.get("cold"), value.get("native"), value.get("inputs")
        stages = tuple(item.get("stage") for item in inputs) if isinstance(inputs, list) else ()
        normal_quit = ("quit-open-menu", "quit-command")
        valid = (
            value.get("stage") == "complete" and value.get("nativeQuitVerified") is True
            and value.get("sameWindowAndAccessiblePage") is True
            and value.get("cleanupQualified") is True
            and value.get("nativeProfileRetainedForGuestTeardown") is True
            and isinstance(cold, dict) and type(cold.get("hwnd")) is int and cold["hwnd"] != 0
            and all(isinstance(cold.get(key), str) and len(cold[key]) == 64
                    and all(char in "0123456789abcdef" for char in cold[key])
                    for key in ("workspaceNameSha256", "documentNameSha256"))
            and cold == value.get("warm") and isinstance(native, dict)
            and native.get("session") == binding["session"]
            and str(native.get("image", "")).casefold() == binding["executable"].casefold()
            and type(native.get("pid")) is int and native["pid"] > 0
            and cold.get("pid") == native["pid"]
            and str(native.get("started", "")).isdigit() and int(native["started"]) > 0
            and stages[:len(ENTRY_INPUTS)] == ENTRY_INPUTS
            and stages[len(ENTRY_INPUTS):] in (normal_quit, normal_quit + ("quit-confirm-stop",))
            and all(item.get("status") == "sent" for item in inputs)
        )
        if not valid:
            raise RuntimeError("Native entry success lacks its ordinary-entry and exit evidence")
    return value


def run(shortcut: Path, executable: Path, session: int, receipt: Path) -> dict:
    """Run once; return a finite result, including failure/unknown cleanup facts.

    The receipt must not already exist. An interrupted run is evidence to inspect,
    never a reason for this function to repeat any input or kill the native app.
    """
    if sys.platform != "win32":
        raise RuntimeError("Ordinary native entry requires a Windows interactive desktop")
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise RuntimeError("Ordinary entry input is scoped to the caller's disposable hosted desktop")
    if type(session) is not int or session <= 0:
        raise ValueError("Expected the exact interactive Windows session")
    shortcut, shortcut_hash = _file(shortcut, ".lnk")
    executable, executable_hash = _file(executable, ".exe")
    receipt = Path(receipt)
    if not receipt.is_absolute() or not receipt.parent.is_dir() or receipt in (shortcut, executable):
        raise ValueError("Expected a separate existing evidence folder")
    binding = {"shortcut": str(shortcut), "shortcutSha256": shortcut_hash,
               "executable": str(executable), "executableSha256": executable_hash,
               "session": session}
    result = {"schema": 1, "binding": binding, "scope": SCOPE, "ok": False,
              "stage": "not-started", "inputs": [], "native": None, "cold": None, "warm": None,
              "nativeQuitVerified": False, "sameWindowAndAccessiblePage": False,
              "failureKind": None, "failureStage": None, "failureHResult": None,
              "cleanupFailureKind": None, "cleanupQualified": False,
              "cleanupScope": CLEANUP_SCOPE,
              "nativeProfileRetainedForGuestTeardown": None,
              "explorerWindowsRetainedForGuestTeardown": [],
              "scriptSha256": hashlib.sha256(SCRIPT.encode()).hexdigest()}
    with receipt.open("x", encoding="utf-8") as output:
        json.dump(result, output, indent=2)
    try:
        code, facts = _invoke(SCRIPT, receipt, timeout=900)
    except subprocess.TimeoutExpired as error:
        result = _read(receipt, binding)
        result.update(ok=False, helperTimedOut=True, outcome="unknown",
                      nativeQuitVerified=False, cleanupQualified=False,
                      helperDiagnostics=_closed_diagnostics(getattr(error, 'entry_diagnostics', None)))
        receipt.write_text(json.dumps(result, indent=2), encoding="utf-8")
        return result
    result = _read(receipt, binding)
    result['helperDiagnostics'] = facts
    if code != 0 or result.get("stage") == "not-started" or 'failure' in facts:
        result["ok"] = False
        result["helperExitCode"] = code
    receipt.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result
