"""One ordinary Explorer cold launch and warm reopen on an owned Windows desktop.

The caller owns the disposable desktop, verified shortcut/native inventory and a
trusted running local host. This helper never starts the native exe itself. It
uses Windows input and reads Windows accessibility; it is not a generic input
bridge. A failed or interrupted input is never replayed. Native preferences and
WebView2 data are left for disposal of the guest, not recursively deleted here.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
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
SCRIPT = r'''
param([Parameter(Mandatory=$true)][string]$Receipt)
$ErrorActionPreference = 'Stop'
$budget=[Diagnostics.Stopwatch]::StartNew()
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,WindowsBase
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
  [DllImport("user32.dll")] public static extern IntPtr GetThreadDesktop(uint thread);
  [DllImport("user32.dll")] public static extern IntPtr GetProcessWindowStation();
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
$r = Get-Content -LiteralPath $Receipt -Raw -Encoding UTF8 | ConvertFrom-Json
$script:reason = 'unexpected-observation-error'
$script:native = $null
$script:window = $null
$script:quitAttempted = $false
$script:coldStarted = 0
$script:warmStarted = 0
$script:explorers = @()
$nativeProfile = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Microsoft\Amplifier for Windows'
$root = [Windows.Automation.AutomationElement]::RootElement
$all = [Windows.Automation.Condition]::TrueCondition
$children = [Windows.Automation.TreeScope]::Children
$descendants = [Windows.Automation.TreeScope]::Descendants

function Refuse([string]$why) { $script:reason=$why; throw [InvalidOperationException]::new($why) }
function Need($yes,[string]$why) { if (!$yes) { Refuse $why } }
function Save {
  $temp=$Receipt+'.writing'
  [IO.File]::WriteAllText($temp,($r | ConvertTo-Json -Depth 12),[Text.UTF8Encoding]::new($false))
  [IO.File]::Replace($temp,$Receipt,$null)
}
function Stage([string]$name) { $r.stage=$name; Save }
function SamePath([string]$a,[string]$b) { [string]::Equals($a,$b,[StringComparison]::OrdinalIgnoreCase) }
function HashText([string]$value) {
  $sha=[Security.Cryptography.SHA256]::Create()
  try { -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($value)) | ForEach-Object {$_.ToString('x2')}) }
  finally { $sha.Dispose() }
}
function Desktop {
  Need ($budget.Elapsed.TotalSeconds -lt 890) 'entry-budget-exhausted'
  Need ((Get-Process -Id $PID).SessionId -eq $r.binding.session -and $r.binding.session -gt 0) 'wrong-session'
  $inputDesktop=[EntryInput]::OpenInputDesktop(0,$false,1)
  try {
    Need ([EntryInput]::Name($inputDesktop) -ceq 'Default') 'input-desktop-not-default'
    Need ([EntryInput]::Name([EntryInput]::GetThreadDesktop([EntryInput]::GetCurrentThreadId())) -ceq 'Default') 'thread-desktop-not-default'
    Need ([EntryInput]::Name([EntryInput]::GetProcessWindowStation()) -ceq 'WinSta0') 'not-interactive-window-station'
  } finally { if($inputDesktop -ne [IntPtr]::Zero) { [void][EntryInput]::CloseDesktop($inputDesktop) } }
}
function Identity([int]$id) {
  $process=Get-Process -Id $id -ErrorAction Stop
  Need ($process.SessionId -eq $r.binding.session) 'process-session-changed'
  $identity=[EntryInput]::Identity($id)
  @{pid=$id; session=$process.SessionId; image=$identity[0]; started=$identity[1]}
}
function SameIdentity($a,$b) {
  $a.pid -eq $b.pid -and $a.session -eq $b.session -and $a.started -ceq $b.started -and (SamePath $a.image $b.image)
}
function Foreground {
  $hwnd=[EntryInput]::GetForegroundWindow(); [uint32]$id=0
  Need ($hwnd -ne [IntPtr]::Zero) 'no-foreground-window'
  [void][EntryInput]::GetWindowThreadProcessId($hwnd,[ref]$id)
  $value=Identity $id; $value.hwnd=$hwnd.ToInt64(); $value
}
function NativeProcesses {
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
function BoundFiles {
  foreach($item in @(@($r.binding.shortcut,$r.binding.shortcutSha256),@($r.binding.executable,$r.binding.executableSha256))) {
    Need ((Get-FileHash -LiteralPath $item[0] -Algorithm SHA256).Hash.ToLowerInvariant() -ceq $item[1]) 'bound-file-changed'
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
    Need (!(Test-Path -LiteralPath $nativeProfile)) 'native-profile-appeared-before-input'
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
  if($phase -ceq 'cold') { Need (@(NativeProcesses).Count -eq 0) 'native-app-already-running'; Need (!(Test-Path -LiteralPath $nativeProfile)) 'native-profile-already-exists' }
  else { Need ((SameIdentity (Foreground) $script:native) -and (Foreground).hwnd -eq $script:window.hwnd) 'warm-native-not-foreground' }
  $before=@($shell.Windows() | ForEach-Object {[long]$_.HWND})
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
  $preferences=Join-Path $nativeProfile 'preferences.json'
  if(!(Test-Path -LiteralPath $preferences)) { return $null }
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
  Need (!(Test-Path -LiteralPath $nativeProfile)) 'native-profile-already-exists'
  Need (@(NativeProcesses).Count -eq 0) 'native-app-already-running'
  $shell=New-Object -ComObject Shell.Application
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


def preflight() -> dict:
    """Parse this exact helper and compile its static API declarations only.

    Run before installing anything. This opens no desktop and performs no input,
    native activation or host observation; native behavior remains unqualified.
    """
    if sys.platform != "win32":
        raise RuntimeError("Native entry helper compilation requires Windows")
    program = r'''
$ErrorActionPreference='Stop'
try {
  $source=[Console]::In.ReadToEnd() | ConvertFrom-Json
  $tokens=$null; $errors=$null
  [void][Management.Automation.Language.Parser]::ParseInput($source.script,[ref]$tokens,[ref]$errors)
  if($errors.Count -ne 0) { exit 11 }
  Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,WindowsBase
  Add-Type -TypeDefinition $source.declarations | Out-Null
  [Console]::Out.Write('native-entry-preflight-ok')
} catch { exit 12 }
'''
    payload = {"script": SCRIPT, "declarations": SCRIPT.split("@'\n", 1)[1].split("\n'@", 1)[0]}
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        completed = subprocess.run(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-STA", "-EncodedCommand",
             base64.b64encode(program.encode("utf-16-le")).decode("ascii")],
            input=json.dumps(payload), text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError("Native entry helper preflight did not complete") from error
    if completed.returncode != 0 or completed.stdout != "native-entry-preflight-ok":
        raise RuntimeError("Native entry helper parsing or compilation failed")
    return {"ok": True, "scriptSha256": hashlib.sha256(SCRIPT.encode()).hexdigest(),
            "scope": "syntax/compile only; no desktop/input/install"}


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
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    with tempfile.TemporaryDirectory(prefix="native-entry-", dir=receipt.parent) as temporary:
        script = Path(temporary) / "ordinary-entry.ps1"
        script.write_text(SCRIPT, encoding="utf-8-sig")
        try:
            completed = subprocess.run(
                [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-STA",
                 "-File", str(script), "-Receipt", str(receipt)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=900, check=False,
            )
        except subprocess.TimeoutExpired:
            result = _read(receipt, binding)
            result.update(ok=False, helperTimedOut=True, outcome="unknown",
                          nativeQuitVerified=False, cleanupQualified=False)
            receipt.write_text(json.dumps(result, indent=2), encoding="utf-8")
            return result
    result = _read(receipt, binding)
    if completed.returncode != 0 or result.get("stage") == "not-started":
        result["ok"] = False
        result["helperExitCode"] = completed.returncode
        receipt.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result
