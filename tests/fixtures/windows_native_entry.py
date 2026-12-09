"""First visible Explorer entry and warm reopen from an observed native baseline.

The caller owns the disposable desktop, verified shortcut/native inventory and a
trusted running local host. This helper never starts the native exe itself. It
uses Windows input and reads Windows accessibility; it is not a generic input
bridge. A failed or interrupted input is never replayed. Native preferences and
WebView2 data are left for disposal of the guest, not recursively deleted here.
Supervised host startup may start the native background shell. Entry admits
either its exact installed identity or positively confirmed process absence;
neither admission asserts an empty WebView2 profile or cache. Read-only
background observation and cleanup still require the exact background shell.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import subprocess
import tempfile
import time


SCOPE = {
    "preparedTrustedHost": True,
    "currentHostedAccount": True,
    "standardUserQualified": False,
    "draftPreservationQualified": False,
    "noReloadQualified": False,
    "modelQualified": False,
    "uiAuthenticationQualified": False,
    "entryTemperature": "observed-baseline-first-visible",
    "freshWebViewProfileQualified": False,
    "visiblePageWitness": "workspace-and-document-accessible-names",
}
ENTRY_INPUTS = tuple(f"{phase}-{step}" for phase in ("first", "warm") for step in (
    "open-explorer", "address-bar", "folder-text", "open-folder", "select-shortcut", "activate-shortcut"))
CLEANUP_SCOPE = ["normal-native-quit", "native-process-absence"]

# Fixed program; paths/data are JSON, never interpolated PowerShell. All input
# passes Act, which saves the proposed action before its last identity check.
# First360/warm240 allow the supported launcher/registration/host entry deadlines;
# Explorer/folder and queued-input settlement have their own short ceilings.
# All observations share890s inside the outer900s bound; expiration never
# permits repeating an input or guessing that its outcome failed.
HEADER = r'''
param([Parameter(Mandatory=$true)][string]$Receipt)
$ErrorActionPreference = 'Stop'
'''
REFUSAL_REASONS = frozenset({
    'unexpected-observation-error', 'entry-budget-exhausted', 'wrong-session',
    'input-desktop-not-default', 'thread-desktop-not-default', 'not-interactive-window-station',
    'process-session-changed', 'process-account-changed', 'no-foreground-window',
    'desktop-shell-absent', 'desktop-shell-changed', 'preflight-session-changed',
    'preflight-session-unverified', 'preflight-session-unreadable', 'preflight-session-not-active',
    'foreground-process-changed', 'foreground-window-changed', 'input-already-held',
    'foreground-changed-before-input', 'input-became-held', 'input-partially-delivered',
    'ambiguous-explorer-window', 'explorer-reused-unowned-window', 'bound-file-changed',
    'native-uninitialized-profile-refused',
    'privacy-screen-complete', 'privacy-screen-incomplete', 'preflight-model-credential-present',
    'privacy-owner-changed', 'privacy-package-changed', 'privacy-geometry-changed',
    'privacy-input-already-recorded', 'privacy-image-unconfirmed',
    *(phase + '-explorer-timeout' for phase in ('preflight', 'first', 'warm', 'synthetic')),
})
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
    if($script:reason -cin @(__REFUSAL_REASONS__)) { $facts.refusalReason=$script:reason }
    if($chain.Count -gt 1) { $facts.wrapperTypes=@($chain[0..($chain.Count-2)]) }
    if($exception -is [System.ComponentModel.Win32Exception] -and $exception.NativeErrorCode -ge 0) {
      $facts.nativeErrorCode=[int]$exception.NativeErrorCode
    }
    [Console]::Out.WriteLine('NATIVE_ENTRY_DIAGNOSTIC='+($facts | ConvertTo-Json -Compress))
  } catch {} # Optional fixed diagnostics never replace the original failure.
}
'''.replace('__REFUSAL_REASONS__', ','.join("'" + reason + "'" for reason in sorted(REFUSAL_REASONS)))
# Only the bounded preflight admits its additional fixed diagnostic reasons;
# the ordinary entry/background/workspace diagnostic allowlist stays unchanged.
PRIVACY_REFUSAL_REASONS = frozenset({
    'privacy-visual-complete', 'privacy-visual-incomplete', 'privacy-controls-mismatch',
    'privacy-point-owner-changed', 'privacy-after-delay-timeout',
    'privacy-desktop-timeout', 'privacy-desktop-unconfirmed',
    'start-owner-unverified', 'start-entry-not-unique', 'start-entry-changed',
    'start-entry-unreadable', 'start-point-owner-changed',
    'start-target-not-unique', 'start-target-unverified', 'start-target-changed',
    'input-element-not-visible', 'input-element-has-no-clickable-point',
    'click-covered-by-another-process',
})
PRIVACY_DIAGNOSTICS = DIAGNOSTICS.replace(
    ','.join("'" + reason + "'" for reason in sorted(REFUSAL_REASONS)),
    ','.join("'" + reason + "'" for reason in sorted(REFUSAL_REASONS | PRIVACY_REFUSAL_REASONS)))
REFUSAL_REASONS |= PRIVACY_REFUSAL_REASONS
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
  [DllImport("user32.dll")] public static extern IntPtr GetShellWindow();
  [DllImport("user32.dll",SetLastError=true)] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
  [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(Point p);
  [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr hwnd,uint flags);
  [UnmanagedFunctionPointer(CallingConvention.Winapi)]
  [return:MarshalAs(UnmanagedType.Bool)]
  delegate bool DesktopWindowCallback(IntPtr hwnd,IntPtr parameter);
  [DllImport("user32.dll",SetLastError=true)]
  [return:MarshalAs(UnmanagedType.Bool)]
  static extern bool EnumDesktopWindows(IntPtr desktop,DesktopWindowCallback callback,IntPtr parameter);
  [DllImport("user32.dll")]
  [return:MarshalAs(UnmanagedType.Bool)]
  static extern bool IsWindowVisible(IntPtr hwnd);
  [DllImport("kernel32.dll")] static extern void SetLastError(uint error);
  [DllImport("user32.dll",EntryPoint="GetWindowLongPtrW",SetLastError=true)]
  static extern IntPtr WindowStyle(IntPtr hwnd,int index);
  public sealed class WindowTypeFacts {
    // state describes the style read; parentState is independent and may be unknown.
    public string state="unreadable", parentState="unreadable";
    public uint? style=null;
    public bool? isChild=null;
    public int? win32Error=null;
    public long? parentHwnd=null;
  }
  public static WindowTypeFacts StartWindowType(IntPtr hwnd) {
    var facts=new WindowTypeFacts();
    // This fixture already qualifies 64-bit x64/ARM64. No alternate ABI.
    if(IntPtr.Size!=8 || hwnd.ToInt64()<=0) return facts;
    try {
      SetLastError(0);
      var style=WindowStyle(hwnd,-16); // GWL_STYLE, a 32-bit bitfield.
      int error=Marshal.GetLastWin32Error();
      if(style==IntPtr.Zero && error!=0) { facts.win32Error=error; return facts; }
      facts.style=unchecked((uint)style.ToInt64());
      facts.isChild=(facts.style.Value & 0x40000000u)!=0; // WS_CHILD
      facts.state="observed";
      var parent=GetAncestor(hwnd,1); // GA_PARENT, never the owner-window link.
      // The existing API binding does not disambiguate null from failure.
      if(parent==IntPtr.Zero) facts.parentState="no-handle";
      else if(parent.ToInt64()>0) { facts.parentHwnd=parent.ToInt64(); facts.parentState="returned"; }
    } catch(Exception) { } // Keep independent fixed facts; no exception text.
    return facts;
  }
  public sealed class DesktopWindowFacts {
    public string state="observing", failure=null;
    public uint targetPid;
    public int visitedCount, targetCount, visibleTargetCount, rootTargetCount;
    public bool complete, truncated;
    public int? win32Error=null;
    public long[] windows=new long[0];
  }
  public static DesktopWindowFacts StartWindows(IntPtr desktop,uint targetPid) {
    if(desktop==IntPtr.Zero || targetPid==0) throw new ArgumentException();
    var facts=new DesktopWindowFacts{targetPid=targetPid};
    var windows=new List<long>();
    DesktopWindowCallback visit=delegate(IntPtr hwnd,IntPtr parameter) {
      // Never unwind an exception through the native callback. An incomplete
      // enumeration is diagnostic only, including its partial counts.
      try {
        facts.visitedCount++;
        if(facts.visitedCount>4096) {
          facts.state="limited"; facts.failure="limit"; return false;
        }
        if(hwnd.ToInt64()<=0) {
          facts.state="unreadable"; facts.failure="window-handle"; return false;
        }
        uint owner;
        if(GetWindowThreadProcessId(hwnd,out owner)==0 || owner==0) {
          facts.win32Error=Marshal.GetLastWin32Error();
          facts.state="unreadable"; facts.failure="window-owner"; return false;
        }
        if(owner!=targetPid) return true;
        facts.targetCount++;
        if(!IsWindowVisible(hwnd)) return true;
        facts.visibleTargetCount++;
        var root=GetAncestor(hwnd,2);
        if(root==IntPtr.Zero) {
          facts.state="unreadable"; facts.failure="root-handle"; return false;
        }
        if(root!=hwnd) return true;
        facts.rootTargetCount++;
        if(windows.Count<8) windows.Add(hwnd.ToInt64());
        else facts.truncated=true;
        return true;
      } catch(Exception) {
        facts.state="unreadable"; facts.failure="callback"; facts.win32Error=null; return false;
      }
    };
    try {
      SetLastError(0);
      bool returned=EnumDesktopWindows(desktop,visit,IntPtr.Zero);
      int error=Marshal.GetLastWin32Error();
      if(facts.state=="observing") {
        if(returned) { facts.state="observed"; facts.complete=true; }
        else { facts.state="unreadable"; facts.failure="enumeration"; facts.win32Error=error; }
      }
    } catch(Exception) {
      facts.state="unreadable"; facts.failure="enumeration-call"; facts.win32Error=null;
    } finally {
      GC.KeepAlive(visit);
      facts.windows=windows.ToArray();
    }
    return facts;
  }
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
  [DllImport("kernel32.dll",CharSet=CharSet.Unicode,ExactSpelling=true)]
  static extern int GetPackageFullName(IntPtr handle,ref uint length,StringBuilder name);
  [DllImport("kernel32.dll",CharSet=CharSet.Unicode,ExactSpelling=true)]
  static extern int GetPackageFamilyName(IntPtr handle,ref uint length,StringBuilder name);
  public static string[] PackageIdentity(uint pid) {
    IntPtr h=OpenProcess(0x1000,false,pid);
    if(h==IntPtr.Zero) return new[]{"unreadable", "", ""};
    try {
      uint n=0,m=0; int code=GetPackageFullName(h,ref n,null);
      if(code==15700) return new[]{"unpackaged", "", ""}; // APPMODEL_ERROR_NO_PACKAGE
      if(code!=122 || n==0 || n>512) return new[]{"unreadable", "", ""};
      var full=new StringBuilder((int)n);
      if(GetPackageFullName(h,ref n,full)!=0 || GetPackageFamilyName(h,ref m,null)!=122 || m==0 || m>512)
        return new[]{"unreadable", "", ""};
      var family=new StringBuilder((int)m);
      if(GetPackageFamilyName(h,ref m,family)!=0) return new[]{"unreadable", "", ""};
      return new[]{"packaged",full.ToString(),family.ToString()};
    } finally { CloseHandle(h); }
  }
  [DllImport("kernel32.dll",SetLastError=true)]
  static extern bool GetProcessTimes(IntPtr handle,out long created,out long exited,out long kernel,out long user);
  [DllImport("advapi32.dll",SetLastError=true)]
  static extern bool OpenProcessToken(IntPtr handle,uint access,out IntPtr token);
  [StructLayout(LayoutKind.Sequential)] struct FileInfo {
    public uint Attributes,CreatedLow,CreatedHigh,AccessLow,AccessHigh,WrittenLow,WrittenHigh;
    public uint Volume,SizeHigh,SizeLow,Links,IndexHigh,IndexLow;
  }
  [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
  static extern IntPtr CreateFileW(string path,uint access,uint share,IntPtr security,uint creation,uint flags,IntPtr template);
  [DllImport("kernel32.dll",SetLastError=true)] static extern bool GetFileInformationByHandle(IntPtr handle,out FileInfo info);
  [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)]
  static extern uint GetFinalPathNameByHandleW(IntPtr handle,StringBuilder path,uint length,uint flags);
  [DllImport("kernel32.dll",SetLastError=true)]
  static extern bool GetFileInformationByHandleEx(IntPtr handle,int kind,[Out] byte[] info,uint length);
  [DllImport("advapi32.dll",SetLastError=true)]
  static extern bool GetTokenInformation(IntPtr token,int kind,IntPtr info,uint length,out uint needed);
  [DllImport("advapi32.dll")] static extern uint GetSecurityInfo(IntPtr handle,int kind,uint requested,
    out IntPtr owner,IntPtr group,IntPtr dacl,IntPtr sacl,out IntPtr descriptor);
  [DllImport("kernel32.dll")] static extern IntPtr LocalFree(IntPtr memory);
  public sealed class ProfileFacts {
    public string disposition="unknown", expectedOwnerSid, ownerSid, volume, fileId;
    public bool? exists, empty;
    public bool plainDirectory, finalPathVerified, enumerationComplete;
  }
  static string DefaultOwner() {
    using(var account=System.Security.Principal.WindowsIdentity.GetCurrent()) {
      uint needed;
      if(GetTokenInformation(account.Token,4,IntPtr.Zero,0,out needed) || Marshal.GetLastWin32Error()!=122 || needed==0 || needed>4096)
        throw new InvalidOperationException();
      var buffer=Marshal.AllocHGlobal((int)needed);
      try {
        if(!GetTokenInformation(account.Token,4,buffer,needed,out needed)) throw new System.ComponentModel.Win32Exception();
        return new System.Security.Principal.SecurityIdentifier(Marshal.ReadIntPtr(buffer)).Value;
      } finally { Marshal.FreeHGlobal(buffer); }
    }
  }
  static string FileOwner(IntPtr handle) {
    IntPtr owner,descriptor;
    uint error=GetSecurityInfo(handle,1,1,out owner,IntPtr.Zero,IntPtr.Zero,IntPtr.Zero,out descriptor);
    if(error!=0) throw new System.ComponentModel.Win32Exception((int)error);
    try { return new System.Security.Principal.SecurityIdentifier(owner).Value; }
    finally { LocalFree(descriptor); }
  }
  static bool ExactDirectory(IntPtr handle,string path,out FileInfo info) {
    if(!GetFileInformationByHandle(handle,out info)) throw new System.ComponentModel.Win32Exception();
    var actual=new StringBuilder(32768);
    uint count=GetFinalPathNameByHandleW(handle,actual,32768,0);
    if(count==0 || count>=32768) throw new System.ComponentModel.Win32Exception();
    string named=actual.ToString();
    if(named.StartsWith(@"\\?\",StringComparison.Ordinal)) named=named.Substring(4);
    return named.Length>=3 && path.Length>=3 &&
      String.Equals(named.Substring(0,2),path.Substring(0,2),StringComparison.OrdinalIgnoreCase) &&
      String.Equals(named.Substring(2),path.Substring(2),StringComparison.Ordinal);
  }
  static bool EmptyDirectory(IntPtr handle) {
    // FILE_FULL_DIR_INFO, directly from this handle: no recursion or file reads.
    // At most two batches: only . and .. can precede an empty result.
    var buffer=new byte[4096];
    for(int batch=0;batch<2;batch++) {
      if(!GetFileInformationByHandleEx(handle,batch==0?15:14,buffer,(uint)buffer.Length)) {
        int error=Marshal.GetLastWin32Error();
        if(error==18) return true; // ERROR_NO_MORE_FILES, never access denied.
        throw new System.ComponentModel.Win32Exception(error);
      }
      int offset=0;
      while(true) {
        if(offset<0 || offset>buffer.Length-68) throw new InvalidOperationException();
        uint next=BitConverter.ToUInt32(buffer,offset), length=BitConverter.ToUInt32(buffer,offset+60);
        if(length!=2 && length!=4) return false;
        if(offset+68+length>buffer.Length) throw new InvalidOperationException();
        string name=Encoding.Unicode.GetString(buffer,offset+68,(int)length);
        if(name!="." && name!="..") return false;
        if(next==0) break;
        if(next<68 || next>buffer.Length-offset) throw new InvalidOperationException();
        offset+=(int)next;
      }
    }
    throw new InvalidOperationException(); // No complete empty result within bound.
  }
  public static void UninitializedProfile(string path,ProfileFacts facts) {
    facts.expectedOwnerSid=DefaultOwner();
    // Read/list/control only; OPEN_EXISTING and OPEN_REPARSE_POINT. No ACL edits.
    var handle=CreateFileW(path,0x20081,7,IntPtr.Zero,3,0x2200000,IntPtr.Zero);
    if(handle==new IntPtr(-1)) {
      int error=Marshal.GetLastWin32Error();
      if(error==2 || error==3) { facts.exists=false; facts.disposition="absent"; return; }
      throw new System.ComponentModel.Win32Exception(error);
    }
    try {
      facts.exists=true;
      FileInfo before;
      facts.finalPathVerified=ExactDirectory(handle,path,out before);
      facts.plainDirectory=(before.Attributes&0x400)==0 && (before.Attributes&0x10)!=0;
      facts.volume=before.Volume.ToString(System.Globalization.CultureInfo.InvariantCulture);
      facts.fileId=(((ulong)before.IndexHigh<<32)|before.IndexLow).ToString(System.Globalization.CultureInfo.InvariantCulture);
      facts.ownerSid=FileOwner(handle);
      if(!facts.plainDirectory || !facts.finalPathVerified) { facts.disposition="path-refused"; return; }
      if(facts.ownerSid!=facts.expectedOwnerSid) { facts.disposition="owner-refused"; return; }
      facts.empty=EmptyDirectory(handle); facts.enumerationComplete=facts.empty.Value;
      FileInfo after;
      if(!ExactDirectory(handle,path,out after) || before.Volume!=after.Volume || before.IndexHigh!=after.IndexHigh ||
         before.IndexLow!=after.IndexLow || before.Attributes!=after.Attributes || facts.ownerSid!=FileOwner(handle)) {
        facts.disposition="changed"; return;
      }
      facts.disposition=facts.empty.Value?"empty":"nonempty";
    } finally { CloseHandle(handle); }
  }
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
  static string Integrity(IntPtr token) {
    // Optional fixed label from the same already-open process token. A failed
    // diagnostic read neither substitutes an identity nor grants input.
    try {
      uint needed;
      if(GetTokenInformation(token,25,IntPtr.Zero,0,out needed) || Marshal.GetLastWin32Error()!=122 || needed==0 || needed>4096)
        return "unknown";
      var buffer=Marshal.AllocHGlobal((int)needed);
      try {
        if(!GetTokenInformation(token,25,buffer,needed,out needed)) return "unknown";
        string sid=new System.Security.Principal.SecurityIdentifier(Marshal.ReadIntPtr(buffer)).Value;
        switch(sid) {
          case "S-1-16-0": return "untrusted";
          case "S-1-16-4096": return "low";
          case "S-1-16-8192": return "medium";
          case "S-1-16-8448": return "medium-plus";
          case "S-1-16-12288": return "high";
          case "S-1-16-16384": return "system";
          case "S-1-16-20480": return "protected";
          default: return "unknown";
        }
      } finally { Marshal.FreeHGlobal(buffer); }
    } catch { return "unknown"; }
  }
  public static string[] Identity(uint pid) {
    var h=OpenProcess(0x1000,false,pid);
    if(h==IntPtr.Zero) throw new System.ComponentModel.Win32Exception();
    try {
      var path=new StringBuilder(32768); uint length=32768; long start,end,kernel,user;
      if(!QueryFullProcessImageName(h,0,path,ref length) || !GetProcessTimes(h,out start,out end,out kernel,out user))
        throw new System.ComponentModel.Win32Exception();
      IntPtr token;
      if(!OpenProcessToken(h,8,out token)) throw new System.ComponentModel.Win32Exception();
      try {
        using(var account=new System.Security.Principal.WindowsIdentity(token)) {
          return new[]{path.ToString(),start.ToString(System.Globalization.CultureInfo.InvariantCulture),account.User.Value,Integrity(token)};
        }
      } finally { CloseHandle(token); }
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
$script:firstStarted = 0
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
  Need ($identity[2] -ceq [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) 'process-account-changed'
  @{pid=$id; session=$process.SessionId; image=$identity[0]; started=$identity[1]; accountSid=$identity[2]; integrity=$identity[3]}
}
function ProcessRole($identity) {
  if(SamePath $identity.image (Join-Path $env:WINDIR 'explorer.exe')) { return 'explorer' }
  if($identity.pid -eq $PID) { return 'caller' }
  if((SamePath $identity.image (Join-Path $env:WINDIR 'System32\conhost.exe')) -or
     (SamePath $identity.image (Join-Path $env:WINDIR 'System32\OpenConsole.exe'))) { return 'console-host' }
  'other'
}
function SameIdentity($a,$b) {
  $a.pid -eq $b.pid -and $a.session -eq $b.session -and $a.started -ceq $b.started -and $a.accountSid -ceq $b.accountSid -and (SamePath $a.image $b.image)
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
function ObserveDesktopShell {
  $r.desktopShell=[pscustomobject]@{
    shellPresent=$null; identityVerified=$false; shellIsExplorer=$null; foregroundIsShell=$null
    callerIntegrity='unknown'; foregroundIntegrity='unknown'; foregroundRole='other'
    pointerSize=[IntPtr]::Size
    inputSize=[Runtime.InteropServices.Marshal]::SizeOf([type][EntryInput+Input])
    keySize=[Runtime.InteropServices.Marshal]::SizeOf([type][EntryInput+Key])
    mouseSize=[Runtime.InteropServices.Marshal]::SizeOf([type][EntryInput+Mouse])
  }
  Save
  try {
    $script:startupStage='shell-window'
    $hwnd=[EntryInput]::GetShellWindow()
    $r.desktopShell.shellPresent=$hwnd -ne [IntPtr]::Zero
    Need ($r.desktopShell.shellPresent) 'desktop-shell-absent'
    $script:startupStage='shell-process'
    [uint32]$id=0
    [void][EntryInput]::GetWindowThreadProcessId($hwnd,[ref]$id)
    $owner=Identity $id
    $caller=Identity $PID
    $foreground=Foreground
    Need (([EntryInput]::GetShellWindow() -eq $hwnd) -and (SameIdentity (Identity $id) $owner)) 'desktop-shell-changed'
    # Windows permits another shell. Its image role is diagnostic, not admission.
    $r.desktopShell.shellIsExplorer=SamePath $owner.image (Join-Path $env:WINDIR 'explorer.exe')
    $r.desktopShell.foregroundIsShell=($foreground.hwnd -eq $hwnd) -and (SameIdentity $foreground $owner)
    $r.desktopShell.callerIntegrity=$caller.integrity
    $r.desktopShell.foregroundIntegrity=$foreground.integrity
    $r.desktopShell.foregroundRole=ProcessRole $foreground
    $r.desktopShell.identityVerified=$true
  } finally { Save }
}
'''

PRIVACY_PACKAGE_FULL = 'Microsoft.Windows.CloudExperienceHost_10.0.26100.1_neutral_neutral_cw5n1h2txyewy'
PRIVACY_PACKAGE_FAMILY = 'Microsoft.Windows.CloudExperienceHost_cw5n1h2txyewy'
# Three retained ordinary first-sign-in captures have these exact opaque
# foreground masks despite different translucent backdrops. These bind the
# privacy title, Location label and its Yes toggle, not a general image match.
PRIVACY_MASK_SHA256 = {
    'title': 'f53bfe670d548065b950c9312138edc685e148a7a73fc54eac01540981556f4a',
    'locationLabel': '10ca0a9aaccb6df5cc7d80227df0d1f1edbe9b251b03d682b1986898c1b0709d',
    'locationYesToggle': '331eaa9d43d7071c0a41a8d44fcc1b6c474ab96288c952cae804924433eb23c7',
}
PRIVACY_INKING_SHA256 = {
    'title': PRIVACY_MASK_SHA256['title'],
    'locationNo': '084694d40f806e86616b1095a6643ebd0757204a1d3c716bfbe17bd369f3f08f',
    'inkingLabel': '2b4fb42de470b5435f38c11a40be7b136821da8952d316f7072cbd531e2db95e',
    'inkingYesToggle': PRIVACY_MASK_SHA256['locationYesToggle'],
}
PRIVACY_NEXT_SHA256 = {
    'title': PRIVACY_MASK_SHA256['title'],
    'next': 'e442f32f3286baa7f2849d14418556aef43c8d675a877d95617d7078dacaf49b',
}
PRIVACY_OFFERS_SHA256 = {
    'title': PRIVACY_MASK_SHA256['title'],
    'personalizedOffersLabel': '4ed07ab9c80fcc2308c85753e584cceffa0e3010c0805ada524d7ab07ed3e98f',
    'personalizedOffersYes': '24889435099c6f4adaf04baa763f597c19bfe5f7aac80f6a49b57b21a039b026',
}
PRIVACY_ACCEPT_SHA256 = {
    'title': PRIVACY_MASK_SHA256['title'],
    'personalizedOffersLabel': PRIVACY_OFFERS_SHA256['personalizedOffersLabel'],
    'personalizedOffersNo': PRIVACY_INKING_SHA256['locationNo'],
    'accept': '9d18b24d76700f8056669f8f7b2eea8d01ce6379640857e039bb44442ff1f130',
}
PRIVACY_INPUTS = ('privacy-location', 'privacy-inking', 'privacy-next', 'privacy-offers', 'privacy-accept')
PRIVACY_VISUAL = r'''
$script:startupStage='privacy-pixels'
Add-Type -AssemblyName System.Drawing
Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition @'
using System;
using System.Drawing;
using System.Drawing.Imaging;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
public static class EntryPrivacyPage {
  public sealed class Result {
    public string title; public string locationLabel; public string locationYesToggle;
    public string locationNo; public string inkingLabel; public string inkingYesToggle; public string next;
    public string personalizedOffersLabel; public string personalizedOffersYes; public string personalizedOffersNo; public string accept;
  }
  private static void Check(Bitmap bitmap) {
    // Format32bppArgb in this little-endian process is byte order B,G,R,A.
    if(!BitConverter.IsLittleEndian || bitmap.Width!=1024 || bitmap.Height!=768 ||
       bitmap.PixelFormat!=PixelFormat.Format32bppArgb) throw new InvalidOperationException();
  }
  public static Result Masks(Bitmap bitmap) {
    Check(bitmap);
    return new Result {
      title=HashRegion(bitmap,new Rectangle(548,110,384,51),0),
      locationLabel=HashRegion(bitmap,new Rectangle(548,267,77,16),0),
      locationYesToggle=HashRegion(bitmap,new Rectangle(548,363,76,24),1)
    };
  }
  public static Result InkingMasks(Bitmap bitmap) {
    Check(bitmap);
    return new Result {
      title=HashRegion(bitmap,new Rectangle(548,110,384,51),0),
      locationNo=HashRegion(bitmap,new Rectangle(600,346,24,24),0),
      inkingLabel=HashRegion(bitmap,new Rectangle(548,489,107,16),0),
      inkingYesToggle=HashRegion(bitmap,new Rectangle(548,569,76,24),1)
    };
  }
  public static Result NextMasks(Bitmap bitmap) {
    Check(bitmap);
    return new Result {
      title=HashRegion(bitmap,new Rectangle(548,110,384,51),0),
      next=HashRegion(bitmap,new Rectangle(803,636,128,40),2)
    };
  }
  public static Result OffersMasks(Bitmap bitmap) {
    Check(bitmap);
    return new Result {
      title=HashRegion(bitmap,new Rectangle(548,110,384,51),0),
      personalizedOffersLabel=HashRegion(bitmap,new Rectangle(548,355,126,16),0),
      personalizedOffersYes=HashRegion(bitmap,new Rectangle(548,487,76,24),1)
    };
  }
  public static Result AcceptMasks(Bitmap bitmap) {
    Check(bitmap);
    return new Result {
      title=HashRegion(bitmap,new Rectangle(548,110,384,51),0),
      personalizedOffersLabel=HashRegion(bitmap,new Rectangle(548,424,126,16),0),
      // Only this current control position is admitted. Reflow refuses rather
      // than searching for another No or inferring its state from input.
      personalizedOffersNo=HashRegion(bitmap,new Rectangle(600,487,24,24),0),
      accept=HashRegion(bitmap,new Rectangle(803,636,128,40),3)
    };
  }
  private static string HashRegion(Bitmap bitmap,Rectangle region,int mode) {
    var data=bitmap.LockBits(region,ImageLockMode.ReadOnly,PixelFormat.Format32bppArgb);
    try {
      int rowBytes=region.Width*4;
      if(data.Width!=region.Width || data.Height!=region.Height || data.PixelFormat!=PixelFormat.Format32bppArgb ||
         data.Scan0==IntPtr.Zero || data.Stride<rowBytes || data.Stride>4096 || data.Stride%4!=0)
        throw new InvalidOperationException();
      // Exact categories at every position; no counts, tolerance, rescaling or
      // OCR. Only the demonstrated backdrop/antialias colors are ignored.
      var pixels=new byte[rowBytes];
      var mask=new byte[region.Width*region.Height];
      for(int row=0;row<region.Height;row++) {
        Marshal.Copy(IntPtr.Add(data.Scan0,checked(row*data.Stride)),pixels,0,rowBytes);
        for(int x=0;x<region.Width;x++) {
          int offset=x*4; byte b=pixels[offset],g=pixels[offset+1],r=pixels[offset+2];
          mask[row*region.Width+x]=(byte)(mode==3 ? (r==255 && g==255 && b==255 ? 1 : 0) : mode==2 ?
            (r==0 && g==103 && b==192 ? 1 : r==255 && g==255 && b==255 ? 2 : 0) :
            (r==0 && g==0 && b==0 ? 1 : mode==1 && r==0 && g==120 && b==215 ? 2 :
             mode==1 && r==255 && g==255 && b==255 ? 3 : 0));
        }
      }
      using(var hash=SHA256.Create()) {
        return BitConverter.ToString(hash.ComputeHash(mask)).Replace("-","").ToLowerInvariant();
      }
    } finally { bitmap.UnlockBits(data); }
  }
}
'@
function PrivacyOwner($owner) {
  Desktop
  $now=Foreground
  Need ((SameIdentity $now $owner) -and $now.hwnd -eq $owner.hwnd) 'privacy-owner-changed'
  Need ($owner.image.StartsWith((Join-Path $env:WINDIR 'System32')+'\',[StringComparison]::OrdinalIgnoreCase)) 'privacy-owner-changed'
  $package=[EntryInput]::PackageIdentity($owner.pid)
  Need ($package[0] -ceq 'packaged' -and $package[1] -ceq '__PRIVACY_FULL__' -and
        $package[2] -ceq '__PRIVACY_FAMILY__') 'privacy-package-changed'
  PrivacyGeometry
}
function PrivacyGeometry {
  Need ([EntryInput]::GetSystemMetrics(76) -eq 0 -and [EntryInput]::GetSystemMetrics(77) -eq 0 -and
        [EntryInput]::GetSystemMetrics(78) -eq 1024 -and [EntryInput]::GetSystemMetrics(79) -eq 768 -and
        [EntryInput]::GetSystemMetrics(0) -eq 1024 -and [EntryInput]::GetSystemMetrics(1) -eq 768) 'privacy-geometry-changed'
}
function PrivacyImageOwner($owner,[string]$phase) {
  if($phase -cne 'acceptAfter') { PrivacyOwner $owner; return }
  # Accept normally ends the privacy window. Bind this new current foreground
  # in the same account/session instead of requiring the obsolete package PID.
  Desktop
  $now=Foreground
  Need ((SameIdentity $now $owner) -and $now.hwnd -eq $owner.hwnd) 'privacy-owner-changed'
  PrivacyGeometry
}
function PrivacyImage($owner,[string]$phase) {
  Stage ('privacy-'+$phase+'-image'); $script:startupStage='privacy-capture'
  $facts=[pscustomobject]@{
    scope='disposable-hosted-default-desktop'; status='observing'; captureAttempted=$false
    shellIdentityVerified=$false; shellIdentityRechecked=$false
    width=0; height=0; bytes=0; sha256=$null
  }
  $r.visualObservation.$phase=$facts; Save
  $bitmap=$null; $graphics=$null; $memory=$null
  try {
    PrivacyImageOwner $owner $phase
    Need ($r.currentSession.state -ceq 'active' -and $r.currentSession.identityVerified) 'preflight-session-not-active'
    $shellHwnd=[EntryInput]::GetShellWindow(); [uint32]$shellPid=0
    Need ($shellHwnd -ne [IntPtr]::Zero) 'desktop-shell-absent'
    [void][EntryInput]::GetWindowThreadProcessId($shellHwnd,[ref]$shellPid)
    $shellOwner=Identity $shellPid
    Need (SamePath $shellOwner.image (Join-Path $env:WINDIR 'explorer.exe')) 'desktop-shell-changed'
    $facts.shellIdentityVerified=$true; $facts.width=1024; $facts.height=768; Save
    Add-Type -AssemblyName System.Drawing
    $bitmap=[Drawing.Bitmap]::new(1024,768,[Drawing.Imaging.PixelFormat]::Format32bppArgb)
    $graphics=[Drawing.Graphics]::FromImage($bitmap)
    PrivacyImageOwner $owner $phase
    Need ([EntryInput]::GetShellWindow() -eq $shellHwnd -and (SameIdentity (Identity $shellPid) $shellOwner)) 'desktop-shell-changed'
    $facts.captureAttempted=$true; Save
    $graphics.CopyFromScreen(0,0,0,0,$bitmap.Size,[Drawing.CopyPixelOperation]::SourceCopy)
    $memory=[IO.MemoryStream]::new()
    $bitmap.Save($memory,[Drawing.Imaging.ImageFormat]::Png)
    Need ($memory.Length -gt 0 -and $memory.Length -le 16777216) 'privacy-image-unconfirmed'
    PrivacyImageOwner $owner $phase
    Need ([EntryInput]::GetShellWindow() -eq $shellHwnd -and (SameIdentity (Identity $shellPid) $shellOwner)) 'desktop-shell-changed'
    $facts.shellIdentityRechecked=$true
    $memory.Position=0; $hash=[Security.Cryptography.SHA256]::Create()
    try { $digest=-join ($hash.ComputeHash($memory) | ForEach-Object {$_.ToString('x2')}) }
    finally { $hash.Dispose() }
    $maskField=$null; $observedMasks=$null
    if($phase -ceq 'before') {
      $masks=[EntryPrivacyPage]::Masks($bitmap)
      $maskField='masks'; $observedMasks=[pscustomobject]@{
        title=$masks.title; locationLabel=$masks.locationLabel; locationYesToggle=$masks.locationYesToggle
      }
    } elseif($phase -ceq 'after') {
      $masks=[EntryPrivacyPage]::InkingMasks($bitmap)
      $maskField='inkingMasks'; $observedMasks=[pscustomobject]@{
        title=$masks.title; locationNo=$masks.locationNo; inkingLabel=$masks.inkingLabel; inkingYesToggle=$masks.inkingYesToggle
      }
    } elseif($phase -ceq 'inkingAfter') {
      $masks=[EntryPrivacyPage]::NextMasks($bitmap)
      $maskField='nextMasks'; $observedMasks=[pscustomobject]@{title=$masks.title; next=$masks.next}
    } elseif($phase -ceq 'nextAfter') {
      $masks=[EntryPrivacyPage]::OffersMasks($bitmap)
      $maskField='offersMasks'; $observedMasks=[pscustomobject]@{
        title=$masks.title; personalizedOffersLabel=$masks.personalizedOffersLabel; personalizedOffersYes=$masks.personalizedOffersYes
      }
    } elseif($phase -ceq 'offersAfter') {
      $masks=[EntryPrivacyPage]::AcceptMasks($bitmap)
      $maskField='acceptMasks'; $observedMasks=[pscustomobject]@{
        title=$masks.title; personalizedOffersLabel=$masks.personalizedOffersLabel
        personalizedOffersNo=$masks.personalizedOffersNo; accept=$masks.accept
      }
    }
    # Retain the Inking outcome and the next page separately. A sent input is
    # never interpreted as a toggle outcome or as consent to Accept.
    $capturePath=$null
    if($phase -ceq 'inkingAfter') {
      Need ($r.visualObservation.inkingControlsMatched -and $r.visualObservation.inkingPointOwnerVerified -and
            $r.visualObservation.inkingDelayComplete -and @($r.inputs).Count -eq 2 -and
            $r.inputs[1].stage -ceq 'privacy-inking' -and $r.inputs[1].status -ceq 'sent') 'privacy-image-unconfirmed'
      $capturePath=$r.desktopImagePath
    } elseif($phase -ceq 'nextAfter') {
      Need ($r.visualObservation.nextControlsMatched -and $r.visualObservation.nextPointOwnerVerified -and
            $r.visualObservation.nextDelayComplete -and @($r.inputs).Count -eq 3 -and
            $r.inputs[2].stage -ceq 'privacy-next' -and $r.inputs[2].status -ceq 'sent') 'privacy-image-unconfirmed'
      $capturePath=$r.nextImagePath
    } elseif($phase -ceq 'offersAfter') {
      Need ($r.visualObservation.offersControlsMatched -and $r.visualObservation.offersPointOwnerVerified -and
            $r.visualObservation.offersDelayComplete -and @($r.inputs).Count -eq 4 -and
            $r.inputs[3].stage -ceq 'privacy-offers' -and $r.inputs[3].status -ceq 'sent') 'privacy-image-unconfirmed'
      $capturePath=$r.offersImagePath
    } elseif($phase -ceq 'acceptAfter') {
      Need ($r.visualObservation.offersNoConfirmed -and $r.visualObservation.acceptControlsMatched -and
            $r.visualObservation.acceptPointOwnerVerified -and @($r.inputs).Count -eq 5 -and
            $r.inputs[4].stage -ceq 'privacy-accept' -and $r.inputs[4].status -ceq 'sent') 'privacy-image-unconfirmed'
      $capturePath=$r.acceptImagePath
    }
    if($null -ne $capturePath) {
      $memory.Position=0
      $file=[IO.File]::Open($capturePath,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write,[IO.FileShare]::None)
      try { $memory.CopyTo($file) } finally { $file.Dispose() }
    }
    $facts.bytes=[int]$memory.Length; $facts.sha256=$digest; $facts.status='captured'
    if($null -ne $maskField) { $r.visualObservation.$maskField=$observedMasks }
  } catch { $facts.status='unreadable'; throw }
  finally {
    if($null -ne $graphics) { $graphics.Dispose() }
    if($null -ne $bitmap) { $bitmap.Dispose() }
    if($null -ne $memory) { $memory.Dispose() }
    Save
  }
}
function PrivacyPoint($owner,[int]$x,[int]$y) {
  PrivacyOwner $owner
  $point=[EntryInput+Point]::new(); $point.X=$x; $point.Y=$y
  $hit=[EntryInput]::WindowFromPoint($point); [uint32]$hitPid=0
  Need ($hit -ne [IntPtr]::Zero) 'privacy-point-owner-changed'
  [void][EntryInput]::GetWindowThreadProcessId($hit,[ref]$hitPid)
  Need ((SameIdentity (Identity $hitPid) $owner) -and
        [EntryInput]::GetAncestor($hit,2) -eq [IntPtr]$owner.hwnd) 'privacy-point-owner-changed'
}
function PrivacyDelay($owner) {
  $delay=[Diagnostics.Stopwatch]::StartNew()
  [void](Wait 'privacy-after-delay' 3 {
    PrivacyOwner $owner
    if($delay.Elapsed.TotalMilliseconds -ge 750) { return $true }
    $null
  })
}
function ObservePrivacyVisual {
  Stage 'privacy-visual'; $script:startupStage='privacy-visual'
  $facts=[pscustomobject]@{
    scope='privacy-page-to-desktop'; status='observing'
    foregroundIdentityVerified=$false; foregroundIdentityRechecked=$false
    packageVerified=$false; geometryVerified=$false; controlsMatched=$false
    pointOwnerVerified=$false; passiveDelayComplete=$false; before=$null; after=$null; masks=$null
    inkingMasks=$null; inkingControlsMatched=$false; inkingPointOwnerVerified=$false
    inkingDelayComplete=$false; inkingAfter=$null
    nextMasks=$null; nextControlsMatched=$false; nextPointOwnerVerified=$false
    nextDelayComplete=$false; nextAfter=$null
    offersMasks=$null; offersControlsMatched=$false; offersPointOwnerVerified=$false
    offersDelayComplete=$false; offersAfter=$null; offersNoConfirmed=$false
    acceptMasks=$null; acceptControlsMatched=$false; acceptPointOwnerVerified=$false
    acceptAfter=$null; desktopTransitionVerified=$false
  }
  $r.visualObservation=$facts; Save; $owner=$null
  try {
    Desktop; $owner=Foreground
    PrivacyOwner $owner
    $facts.foregroundIdentityVerified=$true; $facts.packageVerified=$true; $facts.geometryVerified=$true; Save
    PrivacyImage $owner 'before'
    Need ($facts.before.status -ceq 'captured' -and
          $facts.masks.title -ceq '__PRIVACY_TITLE__' -and
          $facts.masks.locationLabel -ceq '__PRIVACY_LOCATION__' -and
          $facts.masks.locationYesToggle -ceq '__PRIVACY_YES__') 'privacy-controls-mismatch'
    $facts.controlsMatched=$true; Save
    PrivacyPoint $owner 571 375
    $facts.pointOwnerVerified=$true; Save
    Need (@($r.inputs).Count -eq 0) 'privacy-input-already-recorded'
    Act 'privacy-location' $owner ([EntryInput]::Click(571,375))
    PrivacyDelay $owner
    $facts.passiveDelayComplete=$true; Save
    PrivacyImage $owner 'after'
    Need ($facts.after.status -ceq 'captured' -and
          $facts.inkingMasks.title -ceq '__PRIVACY_TITLE__' -and
          $facts.inkingMasks.locationNo -ceq '__PRIVACY_NO__' -and
          $facts.inkingMasks.inkingLabel -ceq '__PRIVACY_INKING__' -and
          $facts.inkingMasks.inkingYesToggle -ceq '__PRIVACY_YES__') 'privacy-controls-mismatch'
    $facts.inkingControlsMatched=$true; Save
    PrivacyPoint $owner 571 581
    $facts.inkingPointOwnerVerified=$true; Save
    Need (@($r.inputs).Count -eq 1 -and $r.inputs[0].status -ceq 'sent') 'privacy-input-already-recorded'
    Act 'privacy-inking' $owner ([EntryInput]::Click(571,581))
    PrivacyDelay $owner
    $facts.inkingDelayComplete=$true; Save
    PrivacyImage $owner 'inkingAfter'
    Need ($facts.inkingAfter.status -ceq 'captured' -and
          $facts.nextMasks.title -ceq '__PRIVACY_TITLE__' -and
          $facts.nextMasks.next -ceq '__PRIVACY_NEXT__') 'privacy-controls-mismatch'
    $facts.nextControlsMatched=$true; Save
    PrivacyPoint $owner 867 656
    $facts.nextPointOwnerVerified=$true; Save
    Need (@($r.inputs).Count -eq 2 -and $r.inputs[1].status -ceq 'sent') 'privacy-input-already-recorded'
    Act 'privacy-next' $owner ([EntryInput]::Click(867,656))
    PrivacyDelay $owner
    $facts.nextDelayComplete=$true; Save
    PrivacyImage $owner 'nextAfter'
    Need ($facts.nextAfter.status -ceq 'captured' -and
          $facts.offersMasks.title -ceq '__PRIVACY_TITLE__' -and
          $facts.offersMasks.personalizedOffersLabel -ceq '__PRIVACY_OFFERS_LABEL__' -and
          $facts.offersMasks.personalizedOffersYes -ceq '__PRIVACY_OFFERS_YES__') 'privacy-controls-mismatch'
    $facts.offersControlsMatched=$true; Save
    PrivacyPoint $owner 571 499
    $facts.offersPointOwnerVerified=$true; Save
    Need (@($r.inputs).Count -eq 3 -and $r.inputs[2].status -ceq 'sent') 'privacy-input-already-recorded'
    Act 'privacy-offers' $owner ([EntryInput]::Click(571,499))
    PrivacyDelay $owner
    $facts.offersDelayComplete=$true; Save
    PrivacyImage $owner 'offersAfter'
    Need ($facts.offersAfter.status -ceq 'captured' -and
          $facts.acceptMasks.title -ceq '__PRIVACY_TITLE__' -and
          $facts.acceptMasks.personalizedOffersLabel -ceq '__PRIVACY_OFFERS_LABEL__' -and
          $facts.acceptMasks.personalizedOffersNo -ceq '__PRIVACY_NO__') 'privacy-controls-mismatch'
    $facts.offersNoConfirmed=$true; Save
    Need ($facts.acceptMasks.accept -ceq '__PRIVACY_ACCEPT__') 'privacy-controls-mismatch'
    $facts.acceptControlsMatched=$true; Save
    PrivacyPoint $owner 867 656
    $facts.acceptPointOwnerVerified=$true; Save
    Need (@($r.inputs).Count -eq 4 -and $r.inputs[3].status -ceq 'sent') 'privacy-input-already-recorded'
    PrivacyOwner $owner
    $facts.foregroundIdentityRechecked=$true; Save
    Act 'privacy-accept' $owner ([EntryInput]::Click(867,656))
    try {
      $desktop=Wait 'privacy-desktop' 15 {
        if([EntryInput]::GetForegroundWindow() -eq [IntPtr]::Zero) { return $null }
        $now=Foreground
        if(SameIdentity $now $owner) { return $null }
        # Windows may leave Start in front after Accept. This bound observes
        # departure from the privacy owner, not readiness for installation.
        # The original Explorer preflight still admits one new window.
        PrivacyImageOwner $now 'acceptAfter'
        $now
      }
    } catch {
      # Retain a freshly bound unknown result, never force the old package
      # identity onto it or replace the original refusal with capture failure.
      $failedStage=$r.stage; $failedStartup=$script:startupStage; $failedReason=$script:reason
      try { PrivacyImage (Foreground) 'acceptAfter' } catch {}
      $r.stage=$failedStage; $script:startupStage=$failedStartup; $script:reason=$failedReason
      throw
    }
    PrivacyImage $desktop 'acceptAfter'
    ObserveDesktopShell
    Need ($r.desktopShell.identityVerified -and $r.desktopShell.shellIsExplorer) 'privacy-desktop-unconfirmed'
    PrivacyImageOwner $desktop 'acceptAfter'
    $facts.desktopTransitionVerified=$true; $facts.status='captured'
  } catch { $facts.status='refused'; throw }
  finally { Save }
}
'''.replace('__PRIVACY_FULL__', PRIVACY_PACKAGE_FULL).replace('__PRIVACY_FAMILY__', PRIVACY_PACKAGE_FAMILY).replace(
    '__PRIVACY_TITLE__', PRIVACY_MASK_SHA256['title']).replace(
    '__PRIVACY_LOCATION__', PRIVACY_MASK_SHA256['locationLabel']).replace(
    '__PRIVACY_YES__', PRIVACY_MASK_SHA256['locationYesToggle']).replace(
    '__PRIVACY_NO__', PRIVACY_INKING_SHA256['locationNo']).replace(
    '__PRIVACY_INKING__', PRIVACY_INKING_SHA256['inkingLabel']).replace(
    '__PRIVACY_NEXT__', PRIVACY_NEXT_SHA256['next']).replace(
    '__PRIVACY_OFFERS_LABEL__', PRIVACY_OFFERS_SHA256['personalizedOffersLabel']).replace(
    '__PRIVACY_OFFERS_YES__', PRIVACY_OFFERS_SHA256['personalizedOffersYes']).replace(
    '__PRIVACY_ACCEPT__', PRIVACY_ACCEPT_SHA256['accept'])

EXPLORER_ADMISSION = r'''
function Act([string]$name,$expected,[EntryInput+Input[]]$inputs,$point=$null) {
  Desktop
  Need (SameIdentity (Foreground) $expected) 'foreground-process-changed'
  Need ((Foreground).hwnd -eq $expected.hwnd) 'foreground-window-changed'
  foreach($key in @(1,2,4,16,17,18,91,92)) { Need (([EntryInput]::GetAsyncKeyState($key) -band 0x8000) -eq 0) 'input-already-held' }
  $event=[pscustomobject]@{stage=$name; status='planned'; atUtc=[DateTime]::UtcNow.ToString('o'); foregroundPid=$expected.pid; foregroundStart=$expected.started; foregroundHwnd=$expected.hwnd; count=$inputs.Length}
  if($name.EndsWith('-open-explorer')) { $r.explorerAdmission.inputStatus=$event.status }
  $r.inputs=@($r.inputs)+@($event); Stage $name
  if($name.StartsWith('synthetic-')) {
    BoundWorkspaceShortcut; BoundFiles
    Need (@(NativeProcesses).Count -eq 0) 'synthetic-process-already-running'
    if($name -ceq 'synthetic-activate-shortcut') {
      $r.launchedAfter=[DateTime]::UtcNow.ToFileTimeUtc().ToString()
      Save
    }
  }
  if($name -in @('first-open-explorer','first-activate-shortcut')) {
    EntryBaseline
  }
  if($name -ceq 'first-activate-shortcut') {
    $script:firstStarted=[DateTime]::UtcNow.ToFileTimeUtc()
    $r.firstLaunchedAfter=$script:firstStarted.ToString(); Save
  }
  if($name -ceq 'preflight-open-explorer' -and $null -ne $r.PSObject.Properties['startEntry']) {
    Need ($null -ne $point) 'start-point-owner-changed'
    StartPoint $expected $point
  }
  Desktop
  $now=Foreground
  Need ((SameIdentity $now $expected) -and $now.hwnd -eq $expected.hwnd) 'foreground-changed-before-input'
  foreach($key in @(1,2,4,16,17,18,91,92)) { Need (([EntryInput]::GetAsyncKeyState($key) -band 0x8000) -eq 0) 'input-became-held' }
  if($name -ceq 'synthetic-activate-shortcut') { $script:workspaceWatch=[Diagnostics.Stopwatch]::StartNew() }
  if($name -ceq 'warm-activate-shortcut') { $script:warmStarted=[DateTime]::UtcNow.ToFileTimeUtc() }
  $sent=[EntryInput]::SendInput($inputs.Length,$inputs,[Runtime.InteropServices.Marshal]::SizeOf([type][EntryInput+Input]))
  $event.status=if($sent -eq $inputs.Length){'sent'}else{'unknown'}
  if($name.EndsWith('-open-explorer')) { $r.explorerAdmission.inputStatus=$event.status }
  Save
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
  if($stage -ceq 'preflight-open-explorer') {
    Need (SameIdentity (Identity $id) $r.startEntry.target) 'click-covered-by-another-process'
    Act $stage $expected ([EntryInput]::Click($p.X,$p.Y)) $p
  } else {
    Need (SameIdentity (Identity $id) $expected) 'click-covered-by-another-process'
    Act $stage $expected ([EntryInput]::Click($p.X,$p.Y))
  }
}
function ExplorerWindow($hwnd,$facts=$null) {
  $views=@($shell.Windows())
  $matches=@($views | Where-Object {[long]$_.HWND -eq $hwnd})
  if($null -ne $facts) {
    $facts.lastShellWindowCount=$views.Count
    $facts.lastMatchingShellWindows=$matches.Count
  }
  Need ($matches.Count -le 1) 'ambiguous-explorer-window'
  if($matches.Count -eq 1) { return $matches[0] }
  $null
}
function ObserveExplorerWindows($before,$facts) {
  # Diagnostic only: keep foreground admission below unchanged. Never collect
  # titles, paths, document contents, or make another window foreground.
  $stage=$script:startupStage; $reason=$script:reason
  $facts.newShellWindowCount=$null; $facts.verifiedNewExplorerWindowCount=$null
  $facts.shellWindowObservation='unreadable'
  try {
    $views=@(ShellWindows)
    if($views.Count -gt 64) { return }
    $facts.lastShellWindowCount=$views.Count
    $new=@($views | Where-Object {$_ -notin $before})
    $facts.newShellWindowCount=$new.Count
    $verified=0
    foreach($hwnd in $new) {
      [uint32]$id=0
      [void][EntryInput]::GetWindowThreadProcessId([IntPtr]$hwnd,[ref]$id)
      $owner=Identity $id
      [uint32]$again=0
      [void][EntryInput]::GetWindowThreadProcessId([IntPtr]$hwnd,[ref]$again)
      if($again -ne $id -or !(SameIdentity (Identity $id) $owner)) {
        $facts.shellWindowObservation='changed'; return
      }
      if((ProcessRole $owner) -ceq 'explorer') { $verified++ }
    }
    $facts.verifiedNewExplorerWindowCount=$verified
    $facts.shellWindowObservation='complete'
  } catch {
    if($script:reason -cin @('process-session-changed','process-account-changed')) {
      $facts.shellWindowObservation='foreign'
    }
  } finally { $script:startupStage=$stage; $script:reason=$reason }
}
function OpenExplorer([string]$phase,[bool]$fromStart=$false) {
  $before=@(ShellWindows)
  $r.explorerAdmission=[pscustomobject]@{
    phase=$phase; inputStatus='not-started'; priorWindowCount=$before.Count
    observations=0; explorerForegroundObservations=0
    lastForegroundIsExplorer=$null; lastForegroundWasPresent=$null
    lastShellWindowCount=$null; lastMatchingShellWindows=$null; admitted=$false
    lastForegroundRole=$null; lastForegroundIntegrity=$null
    newShellWindowCount=$null; verifiedNewExplorerWindowCount=$null; shellWindowObservation='unknown'
  }
  Save
  try {
    if($fromStart) {
      Need ($phase -ceq 'preflight') 'start-owner-unverified'
      StartExplorer
    } else { Act ($phase+'-open-explorer') (Foreground) ([EntryInput]::Chord(@(91,69))) }
    $explorer=Wait ($phase+'-explorer') 30 {
      $f=Foreground
      $facts=$r.explorerAdmission
      $facts.observations++
      $facts.lastForegroundIsExplorer=SamePath $f.image (Join-Path $env:WINDIR 'explorer.exe')
      $facts.lastForegroundRole=ProcessRole $f
      $facts.lastForegroundIntegrity=$f.integrity
      $facts.lastForegroundWasPresent=$null
      $facts.lastShellWindowCount=$null; $facts.lastMatchingShellWindows=$null
      ObserveExplorerWindows $before $facts
      if(!$facts.lastForegroundIsExplorer) { return $null }
      $facts.explorerForegroundObservations++
      $facts.lastForegroundWasPresent=$f.hwnd -in $before
      Need ($f.hwnd -notin $before) 'explorer-reused-unowned-window'
      $view=ExplorerWindow $f.hwnd $facts
      if($null -ne $view) { return $f }
      $null
    }
    $r.explorerAdmission.admitted=$true
    $script:explorers+=@($explorer)
    return $explorer
  } finally {
    $sent=@($r.inputs | Where-Object {$_.stage -ceq ($phase+'-open-explorer')})
    if($sent.Count -eq 1) { $r.explorerAdmission.inputStatus=$sent[0].status }
    Save
  }
}
'''

START_PACKAGE_FAMILY = 'MicrosoftWindows.Client.CBS_cw5n1h2txyewy'
START_TARGET_FAMILY = 'Microsoft.Windows.StartMenuExperienceHost_cw5n1h2txyewy'
# Only the initial hosted preflight uses Start. Later ordinary entry/warm paths
# keep their existing gestures and the same new-Explorer admission owner.
# SearchHost owns foreground focus; StartMenuExperienceHost owns the target root.
START_ENTRY = r'''
function StartCheck([string]$check) { $r.startEntry.ownerCheck=$check; Save }
function StartOwnerObservation($now,$package=$null) {
  $systemImage=$null; $prefix=$env:WINDIR.TrimEnd([char]'\')+'\'
  if($now.image.StartsWith($prefix,[StringComparison]::OrdinalIgnoreCase)) {
    $relative=$now.image.Substring($prefix.Length)
    if($relative.Length -le 512 -and
       $relative -match '^(?:explorer\.exe|(?:System32|SystemApps)\\(?:[A-Za-z0-9_.-]+\\)*[A-Za-z0-9_.-]+\.exe)$' -and
       @($relative.Split([char]'\') | Where-Object {$_ -in @('.','..')}).Count -eq 0) { $systemImage=$relative }
  }
  $observation=[pscustomobject]@{
    pid=$now.pid; session=$now.session; started=$now.started; hwnd=$now.hwnd; integrity=$now.integrity
    systemImage=$systemImage; packageStatus='unobserved'; packageFullName=$null; packageFamilyName=$null
  }
  if($null -ne $package) {
    $observation.packageStatus=$package[0]
    if($package[0] -ceq 'packaged') {
      $observation.packageFullName=$package[1]; $observation.packageFamilyName=$package[2]
    }
  }
  $observation
}
function StartOwner($owner) {
  StartCheck 'desktop'
  Desktop
  StartCheck 'session'
  Need ($r.currentSession.state -ceq 'active' -and $r.currentSession.identityVerified) 'preflight-session-not-active'
  StartCheck 'foreground'
  $now=Foreground
  # Keep observation separate from the verified owner. A wrong system process
  # must stay refused without discarding the facts explaining that refusal.
  $r.startEntry.ownerObservation=StartOwnerObservation $now
  StartCheck 'package-read'
  $package=[EntryInput]::PackageIdentity($now.pid)
  $r.startEntry.ownerObservation.packageStatus=$package[0]
  if($package[0] -ceq 'packaged') {
    $r.startEntry.ownerObservation.packageFullName=$package[1]
    $r.startEntry.ownerObservation.packageFamilyName=$package[2]
  }
  StartCheck 'identity'
  Need ((SameIdentity $now $owner) -and $now.hwnd -eq $owner.hwnd) 'start-owner-unverified'
  $image=Join-Path $env:WINDIR 'SystemApps\__START_FAMILY__\SearchHost.exe'
  StartCheck 'image'
  Need (SamePath $owner.image $image) 'start-owner-unverified'
  StartCheck 'package-status'
  Need ($package[0] -ceq 'packaged') 'start-owner-unverified'
  StartCheck 'package-family'
  Need ($package[2] -ceq '__START_FAMILY__') 'start-owner-unverified'
  StartCheck 'package-name'
  Need ($package[1] -cmatch '^MicrosoftWindows\.Client\.CBS_[0-9.]+_(?:arm64|x64|neutral)_[A-Za-z0-9.]*_cw5n1h2txyewy$') 'start-owner-unverified'
  StartCheck 'verified'
  $package
}
function StartTarget($foreground) {
  [void](StartOwner $foreground)
  StartCheck 'target-processes'
  # Complete inventory first; the screenshot point is never discovery authority.
  $listed=@(Get-Process -ErrorAction Stop)
  $processes=@($listed | Where-Object {
    $_.ProcessName -ieq 'StartMenuExperienceHost' -and $_.SessionId -eq $script:expectedSession
  })
  $r.startEntry.targetProcessCount=$processes.Count; Save
  Need ($processes.Count -eq 1) 'start-target-not-unique'
  StartCheck 'target-identity'
  $target=Identity $processes[0].Id
  StartCheck 'target-image'
  Need (SamePath $target.image (Join-Path $env:WINDIR 'SystemApps\__TARGET_FAMILY__\StartMenuExperienceHost.exe')) 'start-target-unverified'
  $package=[EntryInput]::PackageIdentity($target.pid)
  StartCheck 'target-package-status'
  Need ($package[0] -ceq 'packaged') 'start-target-unverified'
  StartCheck 'target-package-family'
  Need ($package[2] -ceq '__TARGET_FAMILY__') 'start-target-unverified'
  StartCheck 'target-package-name'
  Need ($package[1] -cmatch '^Microsoft\.Windows\.StartMenuExperienceHost_[0-9.]+_(?:arm64|x64|neutral)_[A-Za-z0-9.]*_cw5n1h2txyewy$') 'start-target-unverified'
  StartCheck 'target-windows'
  # Query only the already-qualified Default input desktop, with read access.
  # EnumWindows excludes some system-app windows; no alternate desktop/route.
  $inputDesktop=[EntryInput]::OpenInputDesktop(0,$false,1)
  Need ($inputDesktop -ne [IntPtr]::Zero) 'start-target-unverified'
  try {
    Need ([EntryInput]::Name($inputDesktop) -ceq 'Default') 'input-desktop-not-default'
    # Endpoint observations diagnose timing only, never select a window. Even
    # matching endpoints cannot establish continuous presence during the query.
    $r.startEntry.targetWindowPointObservation=[pscustomobject]@{before=$null; after=$null}
    $r.startEntry.targetWindowPointObservation.before=ObserveStartNativePoint $foreground
    try { $observed=[EntryInput]::StartWindows($inputDesktop,[uint32]$target.pid) }
    finally { $r.startEntry.targetWindowPointObservation.after=ObserveStartNativePoint $foreground }
  } finally { [void][EntryInput]::CloseDesktop($inputDesktop) }
  $r.startEntry.targetWindowObservation=$observed; Save
  Need ($observed.complete -and $observed.state -ceq 'observed') 'start-target-unverified'
  $r.startEntry.targetWindowCount=$observed.rootTargetCount; Save
  if($observed.rootTargetCount -ne 1) { ObserveStartPoint $foreground }
  Need ($observed.rootTargetCount -eq 1 -and !$observed.truncated -and $observed.windows.Count -eq 1) 'start-target-not-unique'
  StartCheck 'target-window'
  $hwnd=[long]$observed.windows[0]; [uint32]$id=0
  Need ($hwnd -gt 0 -and [EntryInput]::GetAncestor([IntPtr]$hwnd,2) -eq [IntPtr]$hwnd) 'start-target-unverified'
  [void][EntryInput]::GetWindowThreadProcessId([IntPtr]$hwnd,[ref]$id)
  Need ($id -eq $target.pid) 'start-target-unverified'
  $target.hwnd=$hwnd; $target.packageFullName=$package[1]; $target.packageFamilyName=$package[2]
  $r.startEntry.targetObservation=StartOwnerObservation $target $package
  StartCheck 'target-recheck'
  [void][EntryInput]::GetWindowThreadProcessId([IntPtr]$hwnd,[ref]$id)
  Need ($id -eq $target.pid -and [EntryInput]::GetAncestor([IntPtr]$hwnd,2) -eq [IntPtr]$hwnd -and
        (SameIdentity (Identity $id) $target) -and
        (([EntryInput]::PackageIdentity($id)) -join '|') -ceq ($package -join '|')) 'start-target-changed'
  if($null -ne $r.startEntry.target) {
    Need ((SameIdentity $target $r.startEntry.target) -and $target.hwnd -eq $r.startEntry.target.hwnd -and
          $target.packageFullName -ceq $r.startEntry.target.packageFullName -and
          $target.packageFamilyName -ceq $r.startEntry.target.packageFamilyName) 'start-target-changed'
  }
  $target
}
function ObserveStartControls($nodes) {
  $o=$r.startEntry.controlObservation
  $counts=@('nameMatches','enabledMatches','onscreenMatches','positiveAreaMatches','visibleMatches','invokeMatches','actionableMatches')
  $o.descendantTotal=$nodes.Count
  if($nodes.Count -gt 4096) { $o.state='over-limit'; Save; return }
  foreach($key in $counts) { $o.$key=0 }
  $candidate=$null; $property='name'
  try {
    foreach($node in $nodes) {
      $candidate=$null; $property='name'; $c=$node.Current
      if($c.Name -cne 'File Explorer') { continue }
      $o.nameMatches++
      $candidate=[pscustomobject]@{
        name='File Explorer'; state='unreadable'; failedProperty=$null
        processId=$null; controlType=$null; enabled=$null; offscreen=$null
        positiveArea=$null; invokeAvailable=$null
      }
      if($o.candidates.Count -lt 8) { $o.candidates+=@($candidate) } else { $o.candidatesTruncated=$true }
      $property='properties'
      $id=$c.ProcessId; $type=$c.ControlType.Id
      if($id -le 0 -or $type -lt 50000 -or $type -ge 51000) { throw [InvalidOperationException]::new() }
      $candidate.processId=$id; $candidate.controlType=$type
      $candidate.enabled=$c.IsEnabled; $candidate.offscreen=$c.IsOffscreen
      $candidate.positiveArea=$c.BoundingRectangle.Width -gt 0 -and $c.BoundingRectangle.Height -gt 0
      $property='invoke'; $invoke=$node.GetCurrentPropertyValue([Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty)
      if($invoke -isnot [bool]) { throw [InvalidOperationException]::new() }
      $candidate.invokeAvailable=$invoke
      if($candidate.enabled) { $o.enabledMatches++ }; if(!$candidate.offscreen) { $o.onscreenMatches++ }
      if($candidate.positiveArea) { $o.positiveAreaMatches++ }
      $visible=$candidate.enabled -and !$candidate.offscreen -and $candidate.positiveArea
      if($visible) { $o.visibleMatches++ }; if($invoke) { $o.invokeMatches++ }
      if($visible -and $invoke) { $o.actionableMatches++ }
      $candidate.state='observed'
    }
    $o.state='observed'
  } catch {
    $o.state='unreadable'; $o.failedProperty=$property
    if($null -ne $candidate) { $candidate.failedProperty=$property }
    foreach($key in $counts) { $o.$key=$null }
  } finally { Save }
}
function ReadStartPointOwners($p) {
  $hit=[EntryInput]::WindowFromPoint($p); $top=[EntryInput]::GetAncestor($hit,2)
  [uint32]$hitPid=0; [uint32]$rootPid=0
  [void][EntryInput]::GetWindowThreadProcessId($hit,[ref]$hitPid)
  [void][EntryInput]::GetWindowThreadProcessId($top,[ref]$rootPid)
  if($hit -eq [IntPtr]::Zero -or $top -eq [IntPtr]::Zero -or $hitPid -eq 0 -or $rootPid -eq 0) { return $null }
  $target=Identity $hitPid; $target.hwnd=$hit.ToInt64()
  $rootOwner=Identity $rootPid; $rootOwner.hwnd=$top.ToInt64()
  $package=[EntryInput]::PackageIdentity($hitPid); $rootPackage=[EntryInput]::PackageIdentity($rootPid)
  @{hit=$hit; top=$top; hitPid=$hitPid; rootPid=$rootPid
    target=$target; rootOwner=$rootOwner; package=$package; rootPackage=$rootPackage}
}
function ObserveStartNativePoint($owner) {
  # Only native identity facts at one endpoint; no UIA, selection or input.
  $savedStage=$r.stage; $savedStartup=$script:startupStage; $savedReason=$script:reason
  $o=[pscustomobject]@{state='unreadable'; phase='desktop'; point=@(750,290)
    hitOwner=$null; rootOwner=$null; rootWindow=$null}
  try {
    Desktop
    $o.phase='foreground'; $foreground=Foreground
    if(!(SameIdentity $foreground $owner) -or $foreground.hwnd -ne $owner.hwnd) { $o.state='changed'; return $o }
    $o.phase='hit'; $p=[EntryInput+Point]::new(); $p.X=750; $p.Y=290
    $native=ReadStartPointOwners $p
    if($null -eq $native) { return $o }
    $o.hitOwner=StartOwnerObservation $native.target $native.package
    $o.rootOwner=StartOwnerObservation $native.rootOwner $native.rootPackage
    $o.phase='window-type'; $o.rootWindow=[EntryInput]::StartWindowType($native.top)
    $o.phase='hit-recheck'; $again=ReadStartPointOwners $p
    if($null -eq $again -or $again.hit -ne $native.hit -or $again.top -ne $native.top -or
       !(SameIdentity $again.target $native.target) -or !(SameIdentity $again.rootOwner $native.rootOwner) -or
       ($again.package -join '|') -cne ($native.package -join '|') -or
       ($again.rootPackage -join '|') -cne ($native.rootPackage -join '|')) { $o.state='changed'; return $o }
    $o.phase='complete'; $o.state='observed'
  } catch {
    if($script:reason -cne $savedReason -and $script:reason -cin @('wrong-session','input-desktop-not-default',
        'thread-desktop-not-default','not-interactive-window-station','process-session-changed',
        'process-account-changed','no-foreground-window')) { $o.state='changed' }
  } finally {
    $r.stage=$savedStage; $script:startupStage=$savedStartup; $script:reason=$savedReason
  }
  $o
}
function ObserveStartPoint($owner) {
  # One screenshot-directed observation only. This point never selects a
  # control or supplies Click/Act; the original selector still refuses below.
  $savedStage=$r.stage; $savedStartup=$script:startupStage; $savedReason=$script:reason
  $o=[pscustomobject]@{state='unreadable'; phase='desktop-before'; point=@(750,290)
    hitOwner=$null; rootOwner=$null; uiaOwner=$null; control=$null}
  $r.startEntry.pointObservation=$o
  try {
    Desktop
    $o.phase='foreground-before'; $before=Foreground
    if(!(SameIdentity $before $owner) -or $before.hwnd -ne $owner.hwnd) { $o.state='changed'; return }
    $o.phase='hit-before'; $p=[EntryInput+Point]::new(); $p.X=750; $p.Y=290
    $native=ReadStartPointOwners $p
    if($null -eq $native) { return }
    $hit=$native.hit; $top=$native.top; $hitPid=$native.hitPid; $rootPid=$native.rootPid
    $target=$native.target; $rootOwner=$native.rootOwner
    $package=$native.package; $rootPackage=$native.rootPackage
    $o.hitOwner=StartOwnerObservation $target $package
    $o.rootOwner=StartOwnerObservation $rootOwner $rootPackage
    $o.phase='uia'; $element=[Windows.Automation.AutomationElement]::FromPoint([Windows.Point]::new(750,290))
    $c=$element.Current; $uiaProcessId=$c.ProcessId; $type=$c.ControlType.Id; $nativeHwnd=$c.NativeWindowHandle
    if($uiaProcessId -le 0 -or $type -lt 50000 -or $type -ge 51000) { return }
    $uiaOwner=Identity $uiaProcessId
    $invoke=$element.GetCurrentPropertyValue([Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty)
    if($invoke -isnot [bool]) { return }
    $o.control=[pscustomobject]@{processId=$uiaProcessId; controlType=$type; nativeHwnd=$nativeHwnd
      nameIsFileExplorer=($c.Name -ceq 'File Explorer'); enabled=$c.IsEnabled; offscreen=$c.IsOffscreen
      positiveArea=($c.BoundingRectangle.Width -gt 0 -and $c.BoundingRectangle.Height -gt 0); invokeAvailable=$invoke}
    # A provider PID alone is not a window-owner binding. Null remains explicitly
    # unqualified; never give it the hit/root HWND when UIA supplies none.
    if($nativeHwnd -gt 0) {
      [uint32]$uiaPid=0
      [void][EntryInput]::GetWindowThreadProcessId([IntPtr]$nativeHwnd,[ref]$uiaPid)
      if($uiaPid -eq $uiaOwner.pid) {
        $uiaOwner.hwnd=[long]$nativeHwnd; $uiaPackage=[EntryInput]::PackageIdentity($uiaPid)
        $o.uiaOwner=StartOwnerObservation $uiaOwner $uiaPackage
      }
    }
    $o.phase='desktop-after'; Desktop
    $o.phase='foreground-after'; $after=Foreground
    if(!(SameIdentity $after $before) -or $after.hwnd -ne $before.hwnd) { $o.state='changed'; return }
    $o.phase='hit-after'; $hitAfter=[EntryInput]::WindowFromPoint($p)
    $topAfter=[EntryInput]::GetAncestor($hitAfter,2); [uint32]$hitPidAfter=0; [uint32]$rootPidAfter=0
    [void][EntryInput]::GetWindowThreadProcessId($hitAfter,[ref]$hitPidAfter)
    [void][EntryInput]::GetWindowThreadProcessId($topAfter,[ref]$rootPidAfter)
    if($hitAfter -ne $hit -or $topAfter -ne $top -or $hitPidAfter -ne $hitPid -or $rootPidAfter -ne $rootPid -or
       !(SameIdentity (Identity $hitPidAfter) $target) -or !(SameIdentity (Identity $rootPidAfter) $rootOwner) -or
       (([EntryInput]::PackageIdentity($hitPidAfter)) -join '|') -cne ($package -join '|') -or
       (([EntryInput]::PackageIdentity($rootPidAfter)) -join '|') -cne ($rootPackage -join '|')) { $o.state='changed'; return }
    $o.phase='uia-after'
    if($element.Current.ProcessId -ne $uiaOwner.pid -or $element.Current.NativeWindowHandle -ne $nativeHwnd -or
       !(SameIdentity (Identity $uiaOwner.pid) $uiaOwner)) {
      $o.state='changed'; return
    }
    if($null -ne $o.uiaOwner) {
      [uint32]$uiaPidAfter=0
      [void][EntryInput]::GetWindowThreadProcessId([IntPtr]$uiaOwner.hwnd,[ref]$uiaPidAfter)
      if($uiaPidAfter -ne $uiaOwner.pid -or
         (([EntryInput]::PackageIdentity($uiaPidAfter)) -join '|') -cne ($uiaPackage -join '|')) { $o.state='changed'; return }
    }
    $o.phase='complete'; $o.state='observed'
  } catch {
    if($script:reason -cne $savedReason -and $script:reason -cin @('wrong-session','input-desktop-not-default',
        'thread-desktop-not-default','not-interactive-window-station','process-session-changed',
        'process-account-changed','no-foreground-window')) { $o.state='changed' }
  } finally {
    # The caller's existing refusal/final Save owns persistence and diagnostics.
    $r.stage=$savedStage; $script:startupStage=$savedStartup; $script:reason=$savedReason
  }
}
function StartControl($owner) {
  # A failed final recheck keeps the original identities, not stale verification.
  $r.startEntry.targetVerified=$false; $r.startEntry.controlVerified=$false
  $r.startEntry.pointOwnerVerified=$false; $r.startEntry.identityRechecked=$false
  $r.startEntry.targetProcessCount=$null; $r.startEntry.targetWindowCount=$null; $r.startEntry.targetObservation=$null
  $r.startEntry.targetWindowObservation=$null; $r.startEntry.targetWindowPointObservation=$null
  $r.startEntry.matches=$null; $r.startEntry.controlObservation=$null
  $target=StartTarget $owner
  if($null -eq $r.startEntry.target) {
    $r.startEntry.target=[pscustomobject]$target
  }
  $r.startEntry.targetVerified=$true; Save
  $window=[Windows.Automation.AutomationElement]::FromHandle([IntPtr]$target.hwnd)
  StartCheck 'control-process'
  Need ($window.Current.ProcessId -eq $target.pid) 'start-target-unverified'
  StartCheck 'verified'
  $r.startEntry.controlObservation=[pscustomobject]@{
    state='observing'; failedProperty=$null; descendantTotal=$null
    nameMatches=$null; enabledMatches=$null; onscreenMatches=$null; positiveAreaMatches=$null
    visibleMatches=$null; invokeMatches=$null; actionableMatches=$null
    candidatesTruncated=$false; candidates=@()
  }
  Save
  try { $nodes=@($window.FindAll($descendants,$all)) }
  catch { $r.startEntry.controlObservation.state='unreadable'; $r.startEntry.controlObservation.failedProperty='enumeration'; Save; throw }
  ObserveStartControls $nodes
  $items=@($nodes | Where-Object {
    $_.Current.Name -ceq 'File Explorer' -and (Visible $_) -and
    $_.GetCurrentPropertyValue([Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty) -eq $true
  })
  $r.startEntry.matches=$items.Count; Save
  if($items.Count -ne 1) { ObserveStartPoint $owner }
  Need ($items.Count -eq 1) 'start-entry-not-unique'
  $element=$items[0]; $c=$element.Current; $id=@($element.GetRuntimeId())
  $invoke=$element.GetCurrentPropertyValue([Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty)
  Need ($c.Name -ceq 'File Explorer' -and $c.IsEnabled -and !$c.IsOffscreen -and $invoke -eq $true -and
        $c.ProcessId -eq $target.pid -and $id.Count -gt 0 -and $id.Count -le 32 -and
        $c.ControlType.Id -ge 50000 -and $c.ControlType.Id -lt 51000 -and
        $c.AutomationId.Length -le 256 -and $c.AutomationId -notmatch '[\x00-\x1f\x7f]') 'start-entry-unreadable'
  $rect=$c.BoundingRectangle; $point=[Windows.Point]::new()
  Need ($element.TryGetClickablePoint([ref]$point)) 'input-element-has-no-clickable-point'
  $px=[int]$point.X; $py=[int]$point.Y
  Need ($rect.X -ge 0 -and $rect.Y -ge 0 -and $rect.Right -le 1024 -and $rect.Bottom -le 768 -and
        $px -ge $rect.X -and $px -lt $rect.Right -and
        $py -ge $rect.Y -and $py -lt $rect.Bottom) 'start-entry-unreadable'
  @{element=$element; facts=[pscustomobject]@{
    name=$c.Name; processId=$c.ProcessId; controlType=$c.ControlType.Id; automationId=$c.AutomationId
    runtimeId=$id; enabled=$c.IsEnabled; offscreen=$c.IsOffscreen
    invokeAvailable=$invoke
    rectangle=@($rect.X,$rect.Y,$rect.Width,$rect.Height); point=@($px,$py)
  }}
}
function StartPoint($owner,$point) {
  $package=StartOwner $owner
  StartCheck 'package-recheck'
  Need ($package[1] -ceq $r.startEntry.owner.packageFullName) 'start-owner-unverified'
  $current=StartControl $owner
  Need (($current.facts | ConvertTo-Json -Compress -Depth 4) -ceq
        ($r.startEntry.control | ConvertTo-Json -Compress -Depth 4)) 'start-entry-changed'
  Need ($point.X -eq $current.facts.point[0] -and $point.Y -eq $current.facts.point[1]) 'start-entry-changed'
  $hit=[EntryInput]::WindowFromPoint($point); [uint32]$id=0
  Need ($hit -ne [IntPtr]::Zero) 'start-point-owner-changed'
  [void][EntryInput]::GetWindowThreadProcessId($hit,[ref]$id)
  Need ((SameIdentity (Identity $id) $r.startEntry.target) -and
        [EntryInput]::GetAncestor($hit,2) -eq [IntPtr]$r.startEntry.target.hwnd) 'start-point-owner-changed'
  # Act has already persisted the planned input. Do not save between this last
  # target check and its final foreground/held-input checks and one SendInput.
  $r.startEntry.controlVerified=$true; $r.startEntry.pointOwnerVerified=$true; $r.startEntry.identityRechecked=$true
}
function StartExplorer {
  $r.startEntry=[pscustomobject]@{
    status='observing'; owner=$null; matches=$null; control=$null
    ownerCheck='not-started'; ownerObservation=$null; controlObservation=$null; pointObservation=$null
    target=$null; targetObservation=$null; targetProcessCount=$null; targetWindowCount=$null
    targetWindowObservation=$null; targetWindowPointObservation=$null
    ownerVerified=$false; targetVerified=$false; controlVerified=$false; pointOwnerVerified=$false; identityRechecked=$false
  }
  Save
  try {
    $owner=Foreground; $package=StartOwner $owner
    $r.startEntry.owner=[pscustomobject]@{
      pid=$owner.pid; session=$owner.session; image=$owner.image; started=$owner.started
      accountSid=$owner.accountSid; integrity=$owner.integrity; hwnd=$owner.hwnd
      packageFullName=$package[1]; packageFamilyName=$package[2]
    }
    $r.startEntry.ownerVerified=$true; Save
    $control=StartControl $owner
    $r.startEntry.control=$control.facts; $r.startEntry.controlVerified=$true; Save
    Click 'preflight-open-explorer' $control.element $owner
    $r.startEntry.status='verified'
  } catch { $r.startEntry.status='refused'; throw }
  finally { Save }
}
'''.replace('__START_FAMILY__', START_PACKAGE_FAMILY).replace('__TARGET_FAMILY__', START_TARGET_FAMILY)

ENTRY_FUNCTIONS = r'''
$script:expectedSession=$r.binding.session
function HashText([string]$value) {
  $sha=[Security.Cryptography.SHA256]::Create()
  try { -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($value)) | ForEach-Object {$_.ToString('x2')}) }
  finally { $sha.Dispose() }
}
function NativeProcesses {
  $script:startupStage='native-processes'
  # A failed enumeration is never evidence of absence. Enumerate completely
  # before filtering; an empty exact-name selection is then a positive result.
  $name=[IO.Path]::GetFileNameWithoutExtension($r.binding.executable)
  $listed=@(Get-Process -ErrorAction Stop)
  foreach($p in @($listed | Where-Object {$_.ProcessName -ieq $name})) {
    Need ($p.SessionId -eq $r.binding.session) 'native-process-in-another-session'
    try { $identity=Identity $p.Id }
    catch {
      # The normal registration/forwarder can exit between enumeration and
      # inspection. Confirm absence; never swallow a live-process refusal.
      $remaining=@(Get-Process -ErrorAction Stop)
      if(@($remaining | Where-Object {$_.Id -eq $p.Id}).Count -eq 0) { continue }
      throw
    }
    Need (SamePath $identity.image $r.binding.executable) 'another-native-image-in-session'
    $identity
  }
}
function Launch([string]$phase) {
  BoundFiles
  if($phase -ceq 'first') { EntryBaseline }
  elseif($phase -ceq 'synthetic') { BoundWorkspaceShortcut; Need (@(NativeProcesses).Count -eq 0) 'synthetic-process-already-running' }
  else { Need ((SameIdentity (Foreground) $script:native) -and (Foreground).hwnd -eq $script:window.hwnd) 'warm-native-not-foreground' }
  $explorer=OpenExplorer $phase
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
  # Both supervised startup and ordinary entry register this installed owner.
  # Preserve those settings; this is not a fresh-cache test.
  $preferences=Join-Path $nativeProfile 'preferences.json'
  if(!(Test-Path -LiteralPath $preferences)) {
    if(!$waitForRegistration) {
      $script:startupStage='native-uninitialized-profile'
      $facts=[EntryInput+ProfileFacts]::new()
      try { [EntryInput]::UninitializedProfile($nativeProfile,$facts) }
      finally { $r.profileObservation=$facts; Save }
      Need ($facts.disposition -cin @('absent','empty')) 'native-uninitialized-profile-refused'
    }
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
  Need ($prefs.localInstallation.registryKey -ceq $r.binding.registryKey -and !$prefs.localInstallation.pendingAction) 'native-installed-registration-differs'
  $origin=[Uri]$prefs.localInstallation.origin
  Need ($origin.IsAbsoluteUri -and $origin.Scheme -ceq 'https' -and !$origin.UserInfo -and $origin.AbsolutePath -ceq '/' -and !$origin.Query -and !$origin.Fragment) 'native-origin-not-https'
  Need ($origin.AbsoluteUri -ceq ([Uri]$services[0].address).AbsoluteUri) 'native-registration-origin-differs'
  $prefs
}
function Baseline([bool]$allowAbsent) {
  $observation=[pscustomobject]@{enumerationComplete=$false;processCount=$null;registration='unobserved';kind='unknown'}
  try {
    $processes=@(NativeProcesses)
    $observation.enumerationComplete=$true; $observation.processCount=$processes.Count
    Need ($processes.Count -le 1) 'multiple-background-processes'
    if($processes.Count -eq 0) {
      $observation.kind='absent'
      if(!$allowAbsent) { return $null }
      $prefs=Registration $false
      $observation.registration=if($null -eq $prefs){'absent'}else{'verified'}
      return @{baseline=$observation;native=$null}
    }
    Need ($processes[0].accountSid -ceq $r.binding.accountSid) 'background-account-changed'
    $windows=@($root.FindAll($children,$all) | Where-Object {$_.Current.ProcessId -eq $processes[0].pid -and (Visible $_)})
    Need ($windows.Count -eq 0) 'background-has-visible-window'
    $prefs=Registration $true
    $observation.registration=if($null -eq $prefs){'absent'}else{'verified'}
    if($null -eq $prefs) { $observation.kind='unready'; return $null }
    $observation.kind='background'
    return @{baseline=$observation;native=$processes[0]}
  } finally {
    # Keep only the last fixed facts, including an incomplete/error observation.
    # Unchanged polling does not repeatedly write the same receipt.
    if(($r.baselineObservation | ConvertTo-Json -Compress) -cne ($observation | ConvertTo-Json -Compress)) {
      $r.baselineObservation=$observation; Save
    }
  }
}
function Background {
  $observed=Baseline $false
  if($null -ne $observed) { return $observed.native }
  $null
}
function EntryBaseline {
  if($r.baseline.kind -ceq 'absent') {
    Need ($r.purpose -ceq 'entry' -and !$r.backgroundVerified -and $null -eq $r.background -and $null -eq $script:native) 'absent-baseline-not-admitted'
    $observed=Baseline $true
    Need ($null -ne $observed -and $observed.baseline.kind -ceq 'absent' -and
          $observed.baseline.registration -ceq $r.baseline.registration) 'absent-baseline-changed'
    foreach($key in @('disposition','expectedOwnerSid','ownerSid','volume','fileId','exists','empty',
                     'plainDirectory','finalPathVerified','enumerationComplete')) {
      Need ($r.profileObservation.$key -ceq $r.profile.$key) 'native-profile-changed'
    }
  } else {
    Need ($r.baseline.kind -ceq 'background' -and $r.backgroundVerified -eq $true -and $null -ne $script:native) 'background-not-admitted'
    Need (SameIdentity (Background) $script:native) 'background-shell-changed'
  }
}
function Workspace {
  $processes=@(NativeProcesses)
  if($processes.Count -eq 0) { return $null }
  foreach($process in $processes) {
    if($null -ne $script:native -and (SameIdentity $process $script:native)) { continue }
    $since=if($script:warmStarted -gt 0){$script:warmStarted}else{$script:firstStarted}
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
'''
ENTRY = r'''
try {
  Stage 'preflight'
  Desktop; BoundFiles
  $script:native=$r.background
  EntryBaseline
  PrepareShell
  Launch 'first'
  $first=Wait 'first-workspace' 360 { Workspace }
  $script:window=$first
  $r.native=$script:native; $r.first=$first; Save
  if($r.purpose -ceq 'entry') {
    Launch 'warm'
    $warm=Wait 'warm-workspace' 240 { Workspace }
    Need ($warm.hwnd -eq $first.hwnd -and $warm.workspaceNameSha256 -ceq $first.workspaceNameSha256 -and $warm.documentNameSha256 -ceq $first.documentNameSha256) 'warm-visible-workspace-changed'
    $r.warm=$warm; $r.sameWindowAndAccessiblePage=$true; Save
  } else { Need ($r.purpose -ceq 'quit') 'unexpected-entry-purpose' }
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
COMMON = HEADER + DIAGNOSTICS + PERSISTENCE + '\ntry {\n' + STARTUP + OBSERVATIONS + EXPLORER_ADMISSION + ENTRY_FUNCTIONS
SCRIPT = COMMON + ENTRY + GUARDED_END
BACKGROUND_BODY = r'''
try {
  Stage 'baseline-observation'
  Desktop; BoundFiles
  $observed=Wait 'native-baseline' 45 { Baseline ($r.purpose -ceq 'entry') }
  $r.baseline=$observed.baseline
  $r.profile=$r.profileObservation
  $r.background=$observed.native; $r.native=$observed.native
  $r.nativeProfileRetainedForGuestTeardown=Test-Path -LiteralPath $nativeProfile
  Stage 'baseline-observed'
} catch {
  Diagnostic $_ $script:startupStage
  $r.failureKind=$script:reason; $r.failureStage=$r.stage
  $r.failureHResult=$_.Exception.HResult; Save
  exit 1
}
'''
BACKGROUND_SCRIPT = COMMON + BACKGROUND_BODY + GUARDED_END

# This is the installed executable's existing disposable-page check, not ordinary
# app entry. Only its launch uses the same guarded foreground Explorer input.
WORKSPACE_SCOPE = {'syntheticWorkspace': True, 'ordinaryEntryQualified': False,
                   'modelQualified': False, 'standardUserQualified': False}
WORKSPACE_INPUTS = tuple('synthetic-' + step.removeprefix('first-') for step in ENTRY_INPUTS[:6])
WORKSPACE_BODY = r'''
function BoundWorkspaceShortcut {
  Need ($r.purpose -ceq 'workspace-self-test') 'wrong-synthetic-purpose'
  Need ($r.binding.argument -ceq '--workspace-self-test' -and
        (SamePath $r.binding.workingDirectory ([IO.Path]::GetDirectoryName($r.binding.executable)))) 'synthetic-command-changed'
  $link=(New-Object -ComObject WScript.Shell).CreateShortcut($r.binding.shortcut)
  Need ((SamePath $link.TargetPath $r.binding.executable) -and $link.Arguments -ceq '--workspace-self-test' -and
        (SamePath $link.WorkingDirectory ([IO.Path]::GetDirectoryName($r.binding.executable)))) 'synthetic-shortcut-changed'
}
try {
  Stage 'synthetic-preflight'; Desktop
  Need (@(NativeProcesses).Count -eq 0) 'synthetic-process-already-running'
  Need (!(Test-Path -LiteralPath $r.binding.shortcut)) 'synthetic-shortcut-already-exists'
  $link=(New-Object -ComObject WScript.Shell).CreateShortcut($r.binding.shortcut)
  $link.TargetPath=$r.binding.executable
  $link.Arguments='--workspace-self-test'
  $link.WorkingDirectory=[IO.Path]::GetDirectoryName($r.binding.executable)
  $link.Save()
  BoundWorkspaceShortcut
  $stream=[IO.File]::OpenRead($r.binding.shortcut)
  try {
    $sha=[Security.Cryptography.SHA256]::Create()
    try { $r.binding.shortcutSha256=-join ($sha.ComputeHash($stream) | ForEach-Object {$_.ToString('x2')}) }
    finally { $sha.Dispose() }
  } finally { $stream.Dispose() }
  Save; PrepareShell; Launch 'synthetic'
  Stage 'synthetic-workspace'
  $process=$null
  try {
    do {
      Desktop
      if($null -eq $process) {
        $found=@(NativeProcesses)
        Need ($found.Count -le 1) 'synthetic-process-ambiguous'
        if($found.Count -eq 1) {
          $script:native=$found[0]
          Need ([long]$script:native.started -ge [long]$r.launchedAfter) 'synthetic-process-predates-input'
          $process=[Diagnostics.Process]::GetProcessById($script:native.pid)
          [void]$process.Handle
          Need (SameIdentity (Identity $process.Id) $script:native) 'synthetic-process-changed'
          $r.native=$script:native; Save
        }
      }
      if($null -ne $process) {
        if($process.HasExited) {
          $r.exited=$true; $r.exitCode=$process.ExitCode; Save; break
        }
        Need (SameIdentity (Identity $process.Id) $script:native) 'synthetic-process-changed'
        $foreground=Foreground
        if(SameIdentity $foreground $script:native) { $r.foreground=$foreground; Save }
      }
      Start-Sleep -Milliseconds 50
    } while($script:workspaceWatch.Elapsed.TotalSeconds -lt 180)
  } finally { if($null -ne $process) { $process.Dispose() } }
  Need ($r.exited -eq $true) 'synthetic-exit-unknown'
  Need ($null -ne $r.foreground) 'synthetic-foreground-not-observed'
  Need ($r.exitCode -eq 0) 'synthetic-check-failed'
  BoundFiles; BoundWorkspaceShortcut
  $r.ok=$true; Stage 'complete'
} catch {
  Diagnostic $_ $script:startupStage
  $r.ok=$false; $r.failureKind=$script:reason; $r.failureStage=$r.stage
  $r.failureHResult=$_.Exception.HResult; Save
} finally {
  $r.explorerWindowsRetainedForGuestTeardown=@($script:explorers | ForEach-Object {$_.hwnd})
  Save
}
if(!$r.ok) { exit 1 }
'''
WORKSPACE_SCRIPT = COMMON + WORKSPACE_BODY + GUARDED_END


OUTPUT_LIMIT = 4096
# The same finite ceiling used by ordinary native/background/workspace receipts.
# Windows PowerShell 5.1's formatted preflight receipt exceeds the output-log
# limit even though its validated fields and private file bindings are small.
NATIVE_RECEIPT_LIMIT = 65536
RECEIPT_PROJECTIONS = {'accepted', 'missing', 'oversized', 'unreadable', 'malformed', 'binding-or-shape'}
FAILURE_STAGES = {'starting', 'syntax', 'loading-assemblies', 'compiling-input', 'reading-receipt',
                  'profile-path', 'automation-root', 'automation-conditions', 'entry-body', 'writing-receipt',
                  'desktop-session', 'desktop-open', 'desktop-input-name', 'desktop-thread-name',
                  'desktop-station-name', 'process-session', 'process-image', 'foreground-window',
                  'foreground-process', 'shell-create', 'shell-windows', 'bound-files',
                  'shell-window', 'shell-process', 'privacy-visual', 'privacy-capture', 'privacy-pixels',
                  'bound-shortcut-read', 'bound-shortcut-result', 'bound-shortcut-compare',
                  'bound-executable-read', 'bound-executable-result', 'bound-executable-compare',
                  'native-processes', 'native-registration', 'native-uninitialized-profile'}
ERROR_TYPES = {'ArgumentException', 'COMException', 'IOException', 'UnauthorizedAccessException',
               'InvalidOperationException', 'PSSecurityException', 'ParseException', 'RuntimeException',
               'MethodInvocationException', 'TypeInitializationException', 'Win32Exception', 'Other',
               'CommandNotFoundException', 'CmdletInvocationException', 'ActionPreferenceStopException',
               'ParameterBindingException', 'ParameterBindingValidationException', 'ParentContainsErrorRecordException'}
ERROR_CATEGORIES = {'SecurityError', 'ParserError', 'PermissionDenied', 'InvalidOperation', 'NotSpecified', 'unclassified'}
INTEGRITY_LEVELS = {'untrusted', 'low', 'medium', 'medium-plus', 'high', 'system', 'protected', 'unknown'}
PROCESS_ROLES = {'explorer', 'caller', 'console-host', 'other'}
SESSION_STATES = {'active', 'disconnected', 'other', 'unknown'}


def _explorer_facts(value):
    """Fixed primitive observations, never window titles, paths or contents."""
    counts = ('priorWindowCount', 'observations', 'explorerForegroundObservations')
    optional_counts = ('lastShellWindowCount', 'lastMatchingShellWindows',
                       'newShellWindowCount', 'verifiedNewExplorerWindowCount')
    flags = ('lastForegroundIsExplorer', 'lastForegroundWasPresent')
    if (not isinstance(value, dict) or set(value) != {
            'phase', 'inputStatus', 'admitted', *counts, *optional_counts, *flags,
            'lastForegroundRole', 'lastForegroundIntegrity', 'shellWindowObservation'}
            or not isinstance(value.get('phase'), str)
            or value['phase'] not in {'preflight', 'first', 'warm', 'synthetic'}
            or not isinstance(value.get('inputStatus'), str)
            or value['inputStatus'] not in {'not-started', 'planned', 'sent', 'unknown'}
            or type(value.get('admitted')) is not bool
            or any(type(value.get(key)) is not int or not 0 <= value[key] < 2**31 for key in counts)
            or any(value.get(key) is not None and (type(value[key]) is not int or not 0 <= value[key] < 2**31)
                   for key in optional_counts)
            or any(value.get(key) is not None and type(value[key]) is not bool for key in flags)
            or value.get('lastForegroundRole') is not None and (
                not isinstance(value['lastForegroundRole'], str) or value['lastForegroundRole'] not in PROCESS_ROLES)
            or value.get('lastForegroundIntegrity') is not None and (
                not isinstance(value['lastForegroundIntegrity'], str) or value['lastForegroundIntegrity'] not in INTEGRITY_LEVELS)
            or not isinstance(value.get('shellWindowObservation'), str)
            or value['shellWindowObservation'] not in {'complete', 'unreadable', 'foreign', 'changed', 'unknown'}):
        return False
    return (value['explorerForegroundObservations'] <= value['observations']
            and (value['lastMatchingShellWindows'] is None
                 or value['lastShellWindowCount'] is not None
                 and value['lastMatchingShellWindows'] <= value['lastShellWindowCount'])
            # ExplorerWindow may take a later snapshot for actual admission;
            # its lastShellWindowCount need not equal the diagnostic sample.
            and (value['verifiedNewExplorerWindowCount'] is None or value['newShellWindowCount'] is not None
                 and value['verifiedNewExplorerWindowCount'] <= value['newShellWindowCount']))


def _shell_facts(value):
    """Fixed desktop-shell observations; unobserved roles remain unknown."""
    flags = ('shellPresent', 'shellIsExplorer', 'foregroundIsShell')
    sizes = ('inputSize', 'keySize', 'mouseSize')
    return (isinstance(value, dict)
            and set(value) == {'identityVerified', 'pointerSize', *flags, *sizes,
                               'callerIntegrity', 'foregroundIntegrity', 'foregroundRole'}
            and type(value.get('identityVerified')) is bool
            and all(value.get(key) is None or type(value[key]) is bool for key in flags)
            and (not value['identityVerified'] or value['shellPresent'] is True
                 and type(value['shellIsExplorer']) is bool and type(value['foregroundIsShell']) is bool)
            and type(value.get('pointerSize')) is int and value['pointerSize'] in {4, 8}
            and all(type(value.get(key)) is int and 0 < value[key] < 65536 for key in sizes)
            and all(isinstance(value.get(key), str) and value[key] in INTEGRITY_LEVELS
                    for key in ('callerIntegrity', 'foregroundIntegrity'))
            and isinstance(value.get('foregroundRole'), str) and value['foregroundRole'] in PROCESS_ROLES)


def _session_facts(value):
    return (isinstance(value, dict) and set(value) == {'state', 'identityVerified'}
            and isinstance(value.get('state'), str) and value['state'] in SESSION_STATES
            and type(value.get('identityVerified')) is bool)


START_OWNER_CHECKS = {'not-started', 'desktop', 'session', 'foreground', 'package-read', 'identity',
                      'image', 'package-status', 'package-family', 'package-name',
                      'control-process', 'package-recheck', 'verified', 'target-processes',
                      'target-identity', 'target-image', 'target-package-status', 'target-package-family',
                      'target-package-name', 'target-windows', 'target-window', 'target-recheck'}


def _start_owner_observation(value):
    """Bounded diagnostics only; never authority to select or click an owner."""
    if (not isinstance(value, dict) or set(value) != {'pid', 'session', 'started', 'hwnd', 'integrity',
            'systemImage', 'packageStatus', 'packageFullName', 'packageFamilyName'}
            or any(type(value[k]) is not int or not 0 < value[k] < limit
                   for k, limit in (('pid', 2**32), ('session', 2**32), ('hwnd', 2**64)))
            or not isinstance(value['started'], str) or not re.fullmatch(r'[1-9][0-9]{0,18}', value['started'])
            or not isinstance(value['integrity'], str) or value['integrity'] not in INTEGRITY_LEVELS
            or not isinstance(value['packageStatus'], str)
            or value['packageStatus'] not in {'unobserved', 'packaged', 'unpackaged', 'unreadable'}):
        return False
    image = value['systemImage']
    if image is not None and (not isinstance(image, str) or len(image) > 512
            or not re.fullmatch(r'(?:explorer\.exe|(?:System32|SystemApps)\\(?:[A-Za-z0-9_.-]+\\)*[A-Za-z0-9_.-]+\.exe)',
                                image, flags=re.IGNORECASE)
            or any(part in {'.', '..'} for part in image.split('\\'))):
        return False
    names = (value['packageFullName'], value['packageFamilyName'])
    return (all(isinstance(name, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,512}', name) for name in names)
            if value['packageStatus'] == 'packaged' else all(name is None for name in names))


def _start_native_windows_observation(value):
    """Only a complete exact-desktop query can count windows for selection."""
    counts = ('visitedCount', 'targetCount', 'visibleTargetCount', 'rootTargetCount')
    failures = {'enumeration', 'enumeration-call', 'window-handle', 'window-owner', 'root-handle', 'callback', 'limit'}
    if (not isinstance(value, dict) or set(value) != {
            'state', 'failure', 'targetPid', *counts, 'complete', 'truncated', 'win32Error', 'windows'}
            or value['state'] not in ('observed', 'unreadable', 'limited')
            or value['failure'] is not None and (not isinstance(value['failure'], str) or value['failure'] not in failures)
            or type(value['targetPid']) is not int or not 0 < value['targetPid'] < 2**32
            or any(type(value[k]) is not int or not 0 <= value[k] <= 4097 for k in counts)
            or type(value['complete']) is not bool or type(value['truncated']) is not bool
            or value['win32Error'] is not None and (type(value['win32Error']) is not int
                or not -(2**31) <= value['win32Error'] < 2**31)
            or not isinstance(value['windows'], list) or len(value['windows']) > 8
            or any(type(hwnd) is not int or not 0 < hwnd < 2**64 for hwnd in value['windows'])
            or len(set(value['windows'])) != len(value['windows'])):
        return False
    if (not value['rootTargetCount'] <= value['visibleTargetCount'] <= value['targetCount']
            <= min(value['visitedCount'], 4096)
            or len(value['windows']) != min(value['rootTargetCount'], 8)
            or value['truncated'] != (value['rootTargetCount'] > 8)):
        return False
    if value['state'] == 'observed':
        return (value['complete'] and value['failure'] is None and value['win32Error'] is None
                and value['visitedCount'] <= 4096)
    if value['complete']:
        return False
    if value['state'] == 'limited':
        return value['failure'] == 'limit' and value['win32Error'] is None and value['visitedCount'] == 4097
    return (value['failure'] in failures - {'limit'} and value['visitedCount'] <= 4096
            and (value['win32Error'] is not None if value['failure'] in {'enumeration', 'window-owner'}
                 else value['win32Error'] is None))


START_CONTROL_COUNTS = ('nameMatches', 'enabledMatches', 'onscreenMatches', 'positiveAreaMatches',
                        'visibleMatches', 'invokeMatches', 'actionableMatches')
START_CONTROL_FAILURES = {'enumeration', 'name', 'properties', 'invoke'}


def _start_control_observation(value):
    """Exact-name candidates and filter counts; incomplete reads are not zero."""
    if (not isinstance(value, dict) or set(value) != {'state', 'failedProperty', 'descendantTotal',
            'candidatesTruncated', 'candidates', *START_CONTROL_COUNTS}
            or value['state'] not in ('observing', 'observed', 'unreadable', 'over-limit')
            or value['failedProperty'] is not None and (not isinstance(value['failedProperty'], str)
                or value['failedProperty'] not in START_CONTROL_FAILURES)
            or value['descendantTotal'] is not None and (type(value['descendantTotal']) is not int
                or not 0 <= value['descendantTotal'] < 2**31)
            or any(value[k] is not None and (type(value[k]) is not int or not 0 <= value[k] <= 4096)
                   for k in START_CONTROL_COUNTS)
            or type(value['candidatesTruncated']) is not bool
            or not isinstance(value['candidates'], list) or len(value['candidates']) > 8):
        return False
    for candidate in value['candidates']:
        if (not isinstance(candidate, dict) or set(candidate) != {'name', 'state', 'failedProperty',
                'processId', 'controlType', 'enabled', 'offscreen', 'positiveArea', 'invokeAvailable'}
                or candidate['name'] != 'File Explorer' or candidate['state'] not in ('observed', 'unreadable')
                or candidate['failedProperty'] is not None and (not isinstance(candidate['failedProperty'], str)
                    or candidate['failedProperty'] not in START_CONTROL_FAILURES - {'enumeration', 'name'})
                or candidate['processId'] is not None and (type(candidate['processId']) is not int
                    or not 0 < candidate['processId'] < 2**32)
                or candidate['controlType'] is not None and (type(candidate['controlType']) is not int
                    or not 50000 <= candidate['controlType'] < 51000)
                or any(candidate[k] is not None and type(candidate[k]) is not bool
                       for k in ('enabled', 'offscreen', 'positiveArea', 'invokeAvailable'))):
            return False
        if candidate['state'] == 'observed':
            if (candidate['failedProperty'] is not None
                    or any(candidate[k] is None for k in ('processId', 'controlType', 'enabled', 'offscreen',
                                                         'positiveArea', 'invokeAvailable'))):
                return False
        elif candidate['failedProperty'] is None:
            return False
    if value['state'] == 'observed':
        if (value['failedProperty'] is not None or value['descendantTotal'] is None
                or value['descendantTotal'] > 4096 or any(value[k] is None for k in START_CONTROL_COUNTS)):
            return False
        names = value['nameMatches']
        return (names <= value['descendantTotal']
                and all(value[k] <= names for k in START_CONTROL_COUNTS)
                and value['visibleMatches'] <= min(value[k] for k in ('enabledMatches', 'onscreenMatches', 'positiveAreaMatches'))
                and value['actionableMatches'] <= min(value['visibleMatches'], value['invokeMatches'])
                and len(value['candidates']) == min(names, 8)
                and value['candidatesTruncated'] == (names > 8)
                and all(c['state'] == 'observed' for c in value['candidates']))
    if any(value[k] is not None for k in START_CONTROL_COUNTS):
        return False
    if value['state'] == 'unreadable':
        return value['failedProperty'] is not None
    return (value['failedProperty'] is None and not value['candidates'] and not value['candidatesTruncated']
            and (value['descendantTotal'] is None if value['state'] == 'observing'
                 else value['descendantTotal'] is not None and value['descendantTotal'] > 4096))


def _start_point_observation(value):
    """One passive sample; even complete facts grant no input authority."""
    phases = {'desktop-before', 'foreground-before', 'hit-before', 'uia', 'desktop-after',
              'foreground-after', 'hit-after', 'uia-after', 'complete'}
    if (not isinstance(value, dict) or set(value) != {
            'state', 'phase', 'point', 'hitOwner', 'rootOwner', 'uiaOwner', 'control'}
            or value['state'] not in ('observed', 'changed', 'unreadable')
            or not isinstance(value['phase'], str) or value['phase'] not in phases
            or value['point'] != [750, 290] or any(type(n) is not int for n in value['point'])
            or any(value[k] is not None and not _start_owner_observation(value[k])
                   for k in ('hitOwner', 'rootOwner', 'uiaOwner'))):
        return False
    control = value['control']
    flags = ('nameIsFileExplorer', 'enabled', 'offscreen', 'positiveArea', 'invokeAvailable')
    if control is not None and (
            not isinstance(control, dict) or set(control) != {'processId', 'controlType', 'nativeHwnd', *flags}
            or type(control['processId']) is not int or not 0 < control['processId'] < 2**32
            or type(control['controlType']) is not int or not 50000 <= control['controlType'] < 51000
            or type(control['nativeHwnd']) is not int or not -(2**31) <= control['nativeHwnd'] < 2**31
            or any(type(control[k]) is not bool for k in flags)):
        return False
    if value['uiaOwner'] is not None and (control is None
            or value['uiaOwner']['pid'] != control['processId'] or value['uiaOwner']['hwnd'] != control['nativeHwnd']):
        return False
    if value['state'] == 'observed':
        return value['phase'] == 'complete' and all(value[k] is not None for k in (
            'hitOwner', 'rootOwner', 'control'))
    return value['phase'] != 'complete'


def _start_window_type_observation(value):
    """Style and parent-handle facts only; null parent does not prove no parent."""
    if (not isinstance(value, dict) or set(value) != {
            'state', 'style', 'isChild', 'win32Error', 'parentState', 'parentHwnd'}
            or value['state'] not in ('observed', 'unreadable')
            or value['parentState'] not in ('returned', 'no-handle', 'unreadable')
            or value['win32Error'] is not None and (type(value['win32Error']) is not int
                or not -(2**31) <= value['win32Error'] < 2**31 or value['win32Error'] == 0)):
        return False
    if value['parentState'] == 'returned':
        if type(value['parentHwnd']) is not int or not 0 < value['parentHwnd'] < 2**64:
            return False
    elif value['parentHwnd'] is not None:
        return False
    if value['state'] == 'observed':
        return (type(value['style']) is int and 0 <= value['style'] < 2**32
                and type(value['isChild']) is bool and value['isChild'] == bool(value['style'] & 0x40000000)
                and value['win32Error'] is None)
    return (value['style'] is None and value['isChild'] is None and value['parentState'] == 'unreadable')


def _start_window_point_observation(value):
    """Two diagnostic endpoints, not continuous-presence or discovery proof."""
    if not isinstance(value, dict) or set(value) != {'before', 'after'}:
        return False
    for sample in value.values():
        if sample is None:
            continue
        if (not isinstance(sample, dict) or set(sample) != {'state', 'phase', 'point', 'hitOwner', 'rootOwner', 'rootWindow'}
                or sample['state'] not in ('observed', 'changed', 'unreadable')
                or sample['phase'] not in ('desktop', 'foreground', 'hit', 'window-type', 'hit-recheck', 'complete')
                or sample['point'] != [750, 290] or any(type(n) is not int for n in sample['point'])
                or any(sample[k] is not None and not _start_owner_observation(sample[k])
                       for k in ('hitOwner', 'rootOwner'))
                or sample['rootWindow'] is not None and (sample['rootOwner'] is None
                    or not _start_window_type_observation(sample['rootWindow']))):
            return False
        if sample['state'] == 'observed':
            if sample['phase'] != 'complete' or any(sample[k] is None for k in ('hitOwner', 'rootOwner', 'rootWindow')):
                return False
        elif sample['phase'] == 'complete':
            return False
    return True


def _start_facts(value):
    """Distinct exact foreground/target roles; observations never grant authority."""
    flags = ('ownerVerified', 'targetVerified', 'controlVerified', 'pointOwnerVerified', 'identityRechecked')
    if (not isinstance(value, dict) or set(value) != {'status', 'owner', 'matches', 'control',
                                                    'ownerCheck', 'ownerObservation', 'controlObservation',
                                                    'pointObservation', 'target', 'targetObservation', 'targetWindowObservation',
                                                    'targetWindowPointObservation',
                                                    'targetProcessCount', 'targetWindowCount', *flags}
            or value['status'] not in ('observing', 'verified', 'refused')
            or not isinstance(value['ownerCheck'], str) or value['ownerCheck'] not in START_OWNER_CHECKS
            or value['ownerObservation'] is not None and not _start_owner_observation(value['ownerObservation'])
            or value['targetObservation'] is not None and not _start_owner_observation(value['targetObservation'])
            or value['targetWindowObservation'] is not None and not _start_native_windows_observation(value['targetWindowObservation'])
            or value['targetWindowPointObservation'] is not None and not _start_window_point_observation(value['targetWindowPointObservation'])
            or value['controlObservation'] is not None and not _start_control_observation(value['controlObservation'])
            or value['pointObservation'] is not None and not _start_point_observation(value['pointObservation'])
            or any(type(value[k]) is not bool for k in flags)
            or any(value[k] is not None and (type(value[k]) is not int or not 0 <= value[k] <= 4096)
                   for k in ('matches', 'targetProcessCount', 'targetWindowCount'))):
        return False
    owner, target, control = value['owner'], value['target'], value['control']
    # Each role has one exact image/package contract, never an interchangeable
    # union. Both use the same closed identity fields.
    for candidate, family, executable, package_name in (
            (owner, START_PACKAGE_FAMILY, 'SearchHost.exe', 'MicrosoftWindows.Client.CBS'),
            (target, START_TARGET_FAMILY, 'StartMenuExperienceHost.exe', 'Microsoft.Windows.StartMenuExperienceHost')):
        if candidate is None:
            continue
        if (not isinstance(candidate, dict) or set(candidate) != {'pid', 'session', 'image', 'started', 'accountSid',
                                                       'integrity', 'hwnd', 'packageFullName', 'packageFamilyName'}
                or any(type(candidate[k]) is not int or not 0 < candidate[k] < limit
                       for k, limit in (('pid', 2**32), ('session', 2**32), ('hwnd', 2**64)))
                or not isinstance(candidate['started'], str) or not re.fullmatch(r'[1-9][0-9]{0,18}', candidate['started'])
                or not isinstance(candidate['accountSid'], str)
                or not re.fullmatch(r'S-1-[0-9]{1,15}(?:-[0-9]{1,10}){1,15}', candidate['accountSid'])
                or not isinstance(candidate['image'], str) or len(candidate['image']) > 32767
                or not candidate['image'].replace('\\', '/').lower().endswith(
                    '/systemapps/' + family.lower() + '/' + executable.lower())
                or not isinstance(candidate['integrity'], str) or candidate['integrity'] not in INTEGRITY_LEVELS
                or candidate['packageFamilyName'] != family
                or not isinstance(candidate['packageFullName'], str) or len(candidate['packageFullName']) > 512
                or not re.fullmatch(re.escape(package_name) + r'_[0-9.]+_(?:arm64|x64|neutral)_[A-Za-z0-9.]*_cw5n1h2txyewy', candidate['packageFullName'])):
            return False
    if owner is not None and target is not None and (owner['pid'] == target['pid'] or owner['hwnd'] == target['hwnd']):
        return False
    if control is not None:
        if (not isinstance(control, dict) or set(control) != {'name', 'processId', 'controlType', 'automationId',
                                                            'runtimeId', 'enabled', 'offscreen', 'invokeAvailable', 'rectangle', 'point'}
                or target is None or control['name'] != 'File Explorer'
                or type(control['processId']) is not int or control['processId'] != target['pid']
                or type(control['controlType']) is not int or not 50000 <= control['controlType'] < 51000
                or not isinstance(control['automationId'], str) or len(control['automationId']) > 256
                or re.search(r'[\x00-\x1f\x7f]', control['automationId'])
                or not isinstance(control['runtimeId'], list) or not 1 <= len(control['runtimeId']) <= 32
                or any(type(n) is not int or not -(2**31) <= n < 2**31 for n in control['runtimeId'])
                or control['enabled'] is not True or control['offscreen'] is not False or control['invokeAvailable'] is not True
                or not isinstance(control['rectangle'], list) or len(control['rectangle']) != 4
                or any(type(n) not in (int, float) or not math.isfinite(n) for n in control['rectangle'])
                or not isinstance(control['point'], list) or len(control['point']) != 2
                or any(type(n) is not int for n in control['point'])):
            return False
        x, y, width, height = control['rectangle']; px, py = control['point']
        if not (0 <= x < x + width <= 1024 and 0 <= y < y + height <= 768
                and x <= px < x + width and y <= py < y + height):
            return False
    return (not value['ownerVerified'] or owner is not None) and (
        not value['targetVerified'] or value['ownerVerified'] and target is not None
        and value['targetProcessCount'] == 1 and value['targetWindowCount'] == 1
        and value['targetWindowObservation'] is not None
        and value['targetWindowObservation']['complete']
        and value['targetWindowObservation']['targetPid'] == target['pid']
        and value['targetWindowObservation']['rootTargetCount'] == 1
        and value['targetWindowObservation']['windows'] == [target['hwnd']]) and (
        not value['controlVerified'] or value['targetVerified'] and control is not None and value['matches'] == 1) and (
        not value['pointOwnerVerified'] or value['controlVerified']) and (
        not value['identityRechecked'] or value['pointOwnerVerified']) and (
        value['status'] != 'verified' or all(value[k] for k in flags))


DESKTOP_IMAGE_LIMIT = 16 * 1024 * 1024


def _desktop_facts(value):
    if (not isinstance(value, dict) or set(value) != {
            'scope', 'status', 'captureAttempted', 'shellIdentityVerified', 'shellIdentityRechecked',
            'width', 'height', 'bytes', 'sha256'}
            or value.get('scope') != 'disposable-hosted-default-desktop'
            or not isinstance(value.get('status'), str)
            or value['status'] not in {'observing', 'captured', 'refused', 'changed', 'unreadable'}
            or any(type(value.get(key)) is not bool for key in (
                'captureAttempted', 'shellIdentityVerified', 'shellIdentityRechecked'))
            or any(type(value.get(key)) is not int or not 0 <= value[key] <= cap
                   for key, cap in (('width', 4096), ('height', 2160), ('bytes', DESKTOP_IMAGE_LIMIT)))
            or value['width'] * value['height'] > 8388608
            or value.get('sha256') is not None and (not isinstance(value['sha256'], str)
                or re.fullmatch(r'[a-f0-9]{64}', value['sha256']) is None)):
        return False
    return value['status'] != 'captured' or (
        value['captureAttempted'] and value['shellIdentityVerified'] and value['shellIdentityRechecked']
        and value['width'] > 0 and value['height'] > 0 and value['bytes'] > 0 and value['sha256'] is not None)


def _privacy_mask_facts(value, expected=PRIVACY_MASK_SHA256):
    return (isinstance(value, dict) and set(value) == set(expected)
            and all(isinstance(digest, str) and re.fullmatch(r'[a-f0-9]{64}', digest) is not None
                    for digest in value.values()))


def _visual_facts(value):
    """Only the fixed privacy sequence; sent is never an observed No/desktop."""
    flags = ('foregroundIdentityVerified', 'foregroundIdentityRechecked', 'packageVerified', 'geometryVerified',
             'controlsMatched', 'pointOwnerVerified', 'passiveDelayComplete',
             'inkingControlsMatched', 'inkingPointOwnerVerified', 'inkingDelayComplete',
             'nextControlsMatched', 'nextPointOwnerVerified', 'nextDelayComplete',
             'offersControlsMatched', 'offersPointOwnerVerified', 'offersDelayComplete', 'offersNoConfirmed',
             'acceptControlsMatched', 'acceptPointOwnerVerified', 'desktopTransitionVerified')
    images = ('before', 'after', 'inkingAfter', 'nextAfter', 'offersAfter', 'acceptAfter')
    masks = {'masks': PRIVACY_MASK_SHA256, 'inkingMasks': PRIVACY_INKING_SHA256, 'nextMasks': PRIVACY_NEXT_SHA256,
             'offersMasks': PRIVACY_OFFERS_SHA256, 'acceptMasks': PRIVACY_ACCEPT_SHA256}
    if (not isinstance(value, dict) or set(value) != {'scope', 'status', *images, *masks, *flags}
            or value.get('scope') != 'privacy-page-to-desktop'
            or not isinstance(value.get('status'), str)
            or value['status'] not in {'observing', 'refused', 'changed', 'unreadable', 'captured'}
            or any(type(value.get(k)) is not bool for k in flags)
            or any(value[k] is not None and not _desktop_facts(value[k]) for k in images)
            or any(value[k] is not None and not _privacy_mask_facts(value[k], expected) for k, expected in masks.items())):
        return False
    def captured(name):
        image = value[name]
        return (image is not None and image['status'] == 'captured'
                and image['width'] == 1024 and image['height'] == 768)
    admitted = all(value[k] for k in ('foregroundIdentityVerified', 'packageVerified', 'geometryVerified'))
    if value['before'] is not None and not admitted:
        return False
    for before, mask, matched, point, delay, after in (
        ('before', 'masks', 'controlsMatched', 'pointOwnerVerified', 'passiveDelayComplete', 'after'),
        ('after', 'inkingMasks', 'inkingControlsMatched', 'inkingPointOwnerVerified', 'inkingDelayComplete', 'inkingAfter'),
        ('inkingAfter', 'nextMasks', 'nextControlsMatched', 'nextPointOwnerVerified', 'nextDelayComplete', 'nextAfter'),
        ('nextAfter', 'offersMasks', 'offersControlsMatched', 'offersPointOwnerVerified', 'offersDelayComplete', 'offersAfter'),
    ):
        if (value[mask] is not None and not captured(before)
                or value[matched] and not (admitted and captured(before) and value[mask] == masks[mask])
                or value[point] and not value[matched]
                or value[delay] and not value[point]
                or value[after] is not None and not value[delay]):
            return False
    accept = value['acceptMasks']
    if (accept is not None and not captured('offersAfter')
            or value['offersNoConfirmed'] and not (captured('offersAfter') and accept is not None
                and all(accept[key] == PRIVACY_ACCEPT_SHA256[key] for key in (
                    'title', 'personalizedOffersLabel', 'personalizedOffersNo')))
            or value['acceptControlsMatched'] and not (value['offersNoConfirmed'] and accept == PRIVACY_ACCEPT_SHA256)
            or value['acceptPointOwnerVerified'] and not value['acceptControlsMatched']
            or value['foregroundIdentityRechecked'] and not value['acceptPointOwnerVerified']
            or value['acceptAfter'] is not None and not (value['acceptPointOwnerVerified'] and value['foregroundIdentityRechecked'])
            or value['desktopTransitionVerified'] and not captured('acceptAfter')):
        return False
    return value['status'] != 'captured' or (all(value[k] for k in flags)
        and all(captured(k) for k in images))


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
    if _profile_facts(value.get('profileObservation')):
        safe['profileObservation'] = dict(value['profileObservation'])
    if _explorer_facts(value.get('explorerAdmission')):
        safe['explorerAdmission'] = dict(value['explorerAdmission'])
    if _shell_facts(value.get('desktopShell')):
        safe['desktopShell'] = dict(value['desktopShell'])
    if _session_facts(value.get('currentSession')):
        safe['currentSession'] = dict(value['currentSession'])
    if _start_facts(value.get('startEntry')):
        start = value['startEntry']
        safe['startEntry'] = {**start,
            'owner': dict(start['owner']) if start['owner'] is not None else None,
            'target': dict(start['target']) if start['target'] is not None else None,
            'ownerObservation': dict(start['ownerObservation']) if start['ownerObservation'] is not None else None,
            'targetObservation': dict(start['targetObservation']) if start['targetObservation'] is not None else None,
            'targetWindowObservation': {**start['targetWindowObservation'],
                'windows': list(start['targetWindowObservation']['windows'])
                } if start['targetWindowObservation'] is not None else None,
            'targetWindowPointObservation': {phase: {
                **sample, 'point': list(sample['point']),
                **{key: dict(sample[key]) if sample[key] is not None else None for key in ('hitOwner', 'rootOwner', 'rootWindow')}
                } if sample is not None else None for phase, sample in start['targetWindowPointObservation'].items()
                } if start['targetWindowPointObservation'] is not None else None,
            'controlObservation': {**start['controlObservation'], 'candidates': [
                dict(c)
                for c in start['controlObservation']['candidates']]} if start['controlObservation'] is not None else None,
            'pointObservation': {**start['pointObservation'], 'point': list(start['pointObservation']['point']),
                **{key: dict(start['pointObservation'][key]) if start['pointObservation'][key] is not None else None
                   for key in ('hitOwner', 'rootOwner', 'uiaOwner', 'control')}} if start['pointObservation'] is not None else None,
            'control': {**start['control'], **{key: list(start['control'][key])
                       for key in ('runtimeId', 'rectangle', 'point')}} if start['control'] is not None else None}
    if _visual_facts(value.get('visualObservation')):
        safe['visualObservation'] = {**value['visualObservation'], **{
            key: dict(value['visualObservation'][key]) if value['visualObservation'][key] is not None else None
            for key in ('before', 'after', 'inkingAfter', 'nextAfter', 'offersAfter', 'acceptAfter',
                        'masks', 'inkingMasks', 'nextMasks', 'offersMasks', 'acceptMasks')}}
    if (isinstance(value.get('privacyInputStatus'), str)
            and value['privacyInputStatus'] in {'not-started', 'planned', 'sent', 'unknown'}):
        safe['privacyInputStatus'] = value['privacyInputStatus']
    inputs = value.get('privacyInputs')
    if (isinstance(inputs, list) and len(inputs) <= len(PRIVACY_INPUTS)
            and all(isinstance(event, dict) and set(event) == {'stage', 'status', 'count'}
                    and event['stage'] == PRIVACY_INPUTS[index]
                    and isinstance(event['status'], str) and event['status'] in {'planned', 'sent', 'unknown'}
                    and type(event['count']) is int and event['count'] == 3
                    and (index == len(inputs) - 1 or event['status'] == 'sent')
                    for index, event in enumerate(inputs))):
        safe['privacyInputs'] = [dict(event) for event in inputs]
    if isinstance(value.get('refusalReason'), str) and value['refusalReason'] in REFUSAL_REASONS:
        safe['refusalReason'] = value['refusalReason']
    if isinstance(value.get('receiptProjection'), str) and value['receiptProjection'] in RECEIPT_PROJECTIONS:
        safe['receiptProjection'] = value['receiptProjection']
    failure = value.get('failure')
    if (isinstance(failure, dict) and isinstance(failure.get('stage'), str)
            and failure['stage'] in FAILURE_STAGES and isinstance(failure.get('errorType'), str)
            and failure['errorType'] in ERROR_TYPES and type(failure.get('hresult')) is int
            and -(2**31) <= failure['hresult'] < 2**31):
        safe['failure'] = {key: failure[key] for key in ('stage', 'errorType', 'hresult')}
        if isinstance(failure.get('refusalReason'), str) and failure['refusalReason'] in REFUSAL_REASONS:
            safe['failure']['refusalReason'] = failure['refusalReason']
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


def _preflight_observation(receipt, initial, *, projection=None):
    """Validate the exact scratch binding before projecting a partial result."""
    projection = projection if isinstance(projection, dict) else {}
    try:
        with receipt.open('rb') as source:
            raw = source.read(NATIVE_RECEIPT_LIMIT + 1)
    except FileNotFoundError:
        projection['receiptProjection'] = 'missing'
        return None
    except OSError:
        projection['receiptProjection'] = 'unreadable'
        return None
    if len(raw) > NATIVE_RECEIPT_LIMIT:
        projection['receiptProjection'] = 'oversized'
        return None
    try:
        value = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeError, ValueError):
        projection['receiptProjection'] = 'malformed'
        return None
    projection['receiptProjection'] = 'binding-or-shape'
    try:
        if not isinstance(value, dict):
            return None
        stage, profile = value.get('stage'), value.get('profileObservation')
        inputs, explorer, shell = value.get('inputs'), value.get('explorerAdmission'), value.get('desktopShell')
        session = value.get('currentSession')
        visual_only = 'visualObservation' in initial
        visual = value.get('visualObservation')
        start = value.get('startEntry')
        stages = ({'not-started', 'privacy-visual', 'privacy-before-image', *PRIVACY_INPUTS,
                   'privacy-after-delay', 'privacy-after-image', 'privacy-inkingAfter-image',
                   'privacy-nextAfter-image', 'privacy-offersAfter-image', 'privacy-acceptAfter-image',
                   'privacy-desktop', 'preflight-open-explorer', 'preflight-explorer', 'startup-ready'} if visual_only else
                  {'not-started', 'preflight-open-explorer', 'preflight-explorer', 'startup-ready'})
        extra = {'visualObservation': visual, 'startEntry': start} if visual_only else {}
        if (stage not in stages
                or profile is not None and not _profile_facts(profile)
                or explorer is not None and (not _explorer_facts(explorer) or explorer['phase'] != 'preflight')
                or shell is not None and not _shell_facts(shell)
                or not _session_facts(session) or session['state'] != initial['currentSession']['state']
                or not isinstance(inputs, list) or len(inputs) > (6 if visual_only else 1)
                or visual_only and (start is not None and (not _start_facts(start)
                                        or any(start[role] is not None and any(
                                            start[role][key] != initial['sessionBinding'][key]
                                            for key in ('session', 'accountSid')) for role in ('owner', 'target')))
                                     or visual is not None and not _visual_facts(visual)
                                     or inputs and visual is None
                                     or explorer is not None and (visual is None or visual['status'] != 'captured'
                                         or len(inputs) < 5 or any(not isinstance(e, dict) or e.get('status') != 'sent'
                                                                  for e in inputs[:5])))
                or value != {**initial, 'stage': stage, 'profileObservation': profile,
                             'inputs': inputs, 'explorerAdmission': explorer, 'desktopShell': shell,
                             'currentSession': session, **extra}):
            return None
        for index, event in enumerate(inputs):
            privacy_input = visual_only and index < len(PRIVACY_INPUTS)
            if (not isinstance(event, dict) or set(event) != {
                    'stage', 'status', 'atUtc', 'foregroundPid', 'foregroundStart', 'foregroundHwnd', 'count'}
                    or event.get('stage') != (PRIVACY_INPUTS[index] if privacy_input else 'preflight-open-explorer')
                    or event.get('status') not in {'planned', 'sent', 'unknown'}
                    or event.get('count') != (3 if visual_only else 4) or type(event['count']) is not int
                    or type(event.get('foregroundPid')) is not int or not 0 < event['foregroundPid'] < 2**32
                    or type(event.get('foregroundHwnd')) is not int or not 0 < event['foregroundHwnd'] < 2**64
                    or not isinstance(event.get('foregroundStart'), str)
                    or not re.fullmatch(r'[1-9][0-9]{0,18}', event['foregroundStart'])
                    or not isinstance(event.get('atUtc'), str)
                    or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{7}Z', event['atUtc'])):
                return None
            if privacy_input:
                point = ('pointOwnerVerified', 'inkingPointOwnerVerified', 'nextPointOwnerVerified',
                         'offersPointOwnerVerified', 'acceptPointOwnerVerified')[index]
                if (not visual[point] or index and (inputs[index - 1]['status'] != 'sent'
                        or any(event[k] != inputs[0][k] for k in ('foregroundPid', 'foregroundStart', 'foregroundHwnd')))):
                    return None
            elif visual_only and (visual['status'] != 'captured' or explorer is None
                                  or start is None or any(start[k] is None for k in ('owner', 'target', 'control'))
                                  or event['status'] != 'planned' and not all(start[key] for key in (
                                      'ownerVerified', 'targetVerified', 'controlVerified', 'pointOwnerVerified', 'identityRechecked'))
                                  or any(event[event_key] != start['owner'][owner_key] for event_key, owner_key in (
                                      ('foregroundPid', 'pid'), ('foregroundStart', 'started'), ('foregroundHwnd', 'hwnd')))
                                  or any(e['status'] != 'sent' for e in inputs[:5])
                                  or all(event[k] == inputs[0][k] for k in ('foregroundPid', 'foregroundStart'))):
                return None
        if visual_only and visual is not None:
            for index, image in enumerate(('after', 'inkingAfter', 'nextAfter', 'offersAfter', 'acceptAfter')):
                if visual[image] is not None and (len(inputs) <= index or inputs[index]['status'] != 'sent'):
                    return None
        projection['receiptProjection'] = 'accepted'
        return value
    except (OSError, ValueError, TypeError):
        return None


def _preflight_diagnostics(facts, observed, projection=None):
    facts = facts if isinstance(facts, dict) else {}
    facts = {**facts, **_closed_diagnostics(projection)}
    if observed is None:
        return facts
    return {**facts, 'profileObservation': observed['profileObservation'],
            'explorerAdmission': observed['explorerAdmission'], 'desktopShell': observed['desktopShell'],
            'currentSession': observed['currentSession'],
            **({'visualObservation': observed['visualObservation'], 'startEntry': observed['startEntry'],
                'privacyInputStatus': observed['inputs'][min(len(observed['inputs']), len(PRIVACY_INPUTS)) - 1]['status']
                    if observed['inputs'] else 'not-started',
                'privacyInputs': [{key: event[key] for key in ('stage', 'status', 'count')}
                                  for event in observed['inputs'][:len(PRIVACY_INPUTS)]]}
               if 'visualObservation' in observed else {})}


def _desktop_destination(destination):
    path = Path(destination) if destination is not None else Path()
    if (not path.is_absolute() or path.name not in {'inno-entry-privacy-after.png', 'inno-entry-privacy-next.png',
                                                  'inno-entry-privacy-offers.png', 'inno-entry-privacy-desktop.png'}
            or os.path.lexists(path)):
        raise ValueError('Use the one new diagnostic desktop image')
    info = path.parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & 0x400
            or path.parent.resolve(strict=True) != path.parent):
        raise ValueError('Use the existing plain diagnostic evidence directory')
    return path


def _publish_desktop_image(source, destination, facts):
    """Publish only this observer's verified native PNG; never reconstruct it."""
    if not _desktop_facts(facts) or facts['status'] != 'captured':
        raise ValueError('The desktop capture is unconfirmed')
    destination = _desktop_destination(destination)
    info = source.lstat()
    if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or getattr(info, 'st_file_attributes', 0) & 0x400
            or not 0 < info.st_size == facts['bytes'] <= DESKTOP_IMAGE_LIMIT):
        raise ValueError('The desktop capture file changed')
    with source.open('rb') as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError('The desktop capture identity changed')
        raw = stream.read(DESKTOP_IMAGE_LIMIT + 1)
    if (len(raw) != facts['bytes'] or len(raw) < 33
            or raw[:16] != b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'
            or int.from_bytes(raw[16:20], 'big') != facts['width']
            or int.from_bytes(raw[20:24], 'big') != facts['height']
            or hashlib.sha256(raw).hexdigest() != facts['sha256']):
        raise ValueError('The native PNG does not match its closed receipt')
    with destination.open('xb') as output:
        output.write(raw)


def preflight(*, current_session=None, desktop_image=None) -> dict:
    """Complete only the observed privacy page, then prove ordinary Explorer entry.

    Each privacy action requires fixed control masks and live point ownership.
    Accept requires a separately observed No and its own exact label. A fresh
    same-account Start control supplies one ordinary File Explorer click; the
    original new-Explorer admission must complete before installation.
    """
    if sys.platform != "win32":
        raise RuntimeError("Native entry helper compilation requires Windows")
    if os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted':
        raise RuntimeError("Privacy visual observation requires the disposable hosted desktop")
    if 'CONSUMER_QUALIFICATION_OPENAI_API_KEY' in os.environ:
        raise PreflightFailure({'refusalReason': 'preflight-model-credential-present'})
    destination = _desktop_destination(desktop_image)
    if destination.name != 'inno-entry-privacy-after.png':
        raise ValueError('Use the fixed Inking after-image destination')
    next_destination = _desktop_destination(destination.with_name('inno-entry-privacy-next.png'))
    offers_destination = _desktop_destination(destination.with_name('inno-entry-privacy-offers.png'))
    accept_destination = _desktop_destination(destination.with_name('inno-entry-privacy-desktop.png'))
    # Reuse the caller's existing account/session reader. Its raw names/listing
    # never enter the artifact. Only a positively active session is observed.
    session_facts = {'state': 'unknown', 'identityVerified': False}
    if not callable(current_session):
        raise PreflightFailure({'currentSession': session_facts, 'refusalReason': 'preflight-session-unverified'})
    try:
        session = current_session()
    except Exception:
        raise PreflightFailure({'currentSession': session_facts, 'refusalReason': 'preflight-session-unreadable'}) from None
    if (not isinstance(session, dict) or set(session) != {'session', 'accountSid', 'state'}
            or type(session.get('session')) is not int or not 0 < session['session'] < 2**32
            or not isinstance(session.get('accountSid'), str)
            or re.fullmatch(r'S-1-[0-9]{1,15}(?:-[0-9]{1,10}){1,15}', session['accountSid']) is None
            or not isinstance(session.get('state'), str) or session['state'] not in SESSION_STATES):
        raise PreflightFailure({'currentSession': session_facts, 'refusalReason': 'preflight-session-unverified'})
    session_facts['state'] = session['state']
    if session['state'] != 'active':
        raise PreflightFailure({'currentSession': {**session_facts, 'identityVerified': True},
                                'refusalReason': 'preflight-session-not-active'})
    session_binding = {key: session[key] for key in ('session', 'accountSid')}
    program = HEADER + PRIVACY_DIAGNOSTICS + PERSISTENCE + r'''
try {
  $script:startupStage='syntax'
  $source=[Console]::In.ReadToEnd() | ConvertFrom-Json
  $tokens=$null; $errors=$null
  [void][Management.Automation.Language.Parser]::ParseInput($source.script,[ref]$tokens,[ref]$errors)
  if($errors.Count -ne 0) { throw [InvalidOperationException]::new() }
  [void][Management.Automation.Language.Parser]::ParseInput($source.backgroundScript,[ref]$tokens,[ref]$errors)
  if($errors.Count -ne 0) { throw [InvalidOperationException]::new() }
  [void][Management.Automation.Language.Parser]::ParseInput($source.workspaceScript,[ref]$tokens,[ref]$errors)
  if($errors.Count -ne 0) { throw [InvalidOperationException]::new() }
''' + STARTUP + OBSERVATIONS + EXPLORER_ADMISSION + PRIVACY_VISUAL + START_ENTRY + r'''
$script:startupStage='desktop-session'
$script:expectedSession=(Get-Process -Id $PID).SessionId
Need ($script:expectedSession -eq $r.sessionBinding.session -and
      [Security.Principal.WindowsIdentity]::GetCurrent().User.Value -ceq $r.sessionBinding.accountSid) 'preflight-session-changed'
$r.currentSession.identityVerified=$true; Save
Desktop
BoundFiles
[void](Foreground)
$script:startupStage='native-uninitialized-profile'
$facts=[EntryInput+ProfileFacts]::new()
try { [EntryInput]::UninitializedProfile($r.profileProbePath,$facts) }
finally { $r.profileObservation=$facts; Save }
Need ($facts.disposition -ceq 'empty') 'native-uninitialized-profile-refused'
ObserveDesktopShell
ObservePrivacyVisual
PrepareShell
[void](ShellWindows)
[void](OpenExplorer 'preflight' $true)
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
        lexical_profile = Path(temporary) / 'uninitialized-profile'
        lexical_profile.mkdir()
        before = lexical_profile.lstat()
        if (not stat.S_ISDIR(before.st_mode) or getattr(before, 'st_file_attributes', 0) & 0x400
                or before.st_ino <= 0):
            raise PreflightFailure({})
        # tempfile guarantees an absolute name, not the Windows final spelling.
        # Normalize only this newly-created scratch and retain its exact object;
        # the real native profile's path comparison remains unchanged.
        profile = lexical_profile.resolve(strict=True)
        identity = (lexical_profile.lstat(), profile.lstat())
        if (any(not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
                or info.st_ino <= 0 for info in identity)
                or any(not os.path.samestat(before, info) for info in identity)):
            raise PreflightFailure({})
        normalization = {'spellingChanged': str(profile) != str(lexical_profile), 'identityPreserved': True}
        initial = {'schema': 1, 'stage': 'not-started', 'binding': binding,
                   'sessionBinding': session_binding, 'currentSession': session_facts,
                   'profileProbePath': str(profile), 'profileObservation': None,
                   'inputs': [], 'explorerAdmission': None, 'desktopShell': None, 'visualObservation': None, 'startEntry': None,
                   'desktopImagePath': str(Path(temporary) / 'after.png'),
                   'nextImagePath': str(Path(temporary) / 'next.png'),
                   'offersImagePath': str(Path(temporary) / 'offers.png'),
                   'acceptImagePath': str(Path(temporary) / 'desktop.png'),
                   'profileProbeNormalization': normalization,
                   'scriptSha256': hashlib.sha256(SCRIPT.encode()).hexdigest(),
                   'observationScriptSha256': hashlib.sha256(BACKGROUND_SCRIPT.encode()).hexdigest(),
                   'workspaceScriptSha256': hashlib.sha256(WORKSPACE_SCRIPT.encode()).hexdigest()}
        receipt.write_text(json.dumps(initial), encoding='utf-8')
        projection = {}
        invocation_error = None
        try:
            code, facts = _invoke(program, receipt, timeout=60,
                                  input=json.dumps({'script': SCRIPT, 'backgroundScript': BACKGROUND_SCRIPT,
                                                    'workspaceScript': WORKSPACE_SCRIPT}).encode())
        except (OSError, subprocess.TimeoutExpired) as error:
            facts = getattr(error, 'entry_diagnostics', {})
            invocation_error = error
            code = None  # Retain any verified earlier image; never infer completion.
        observed = _preflight_observation(receipt, initial, projection=projection)
        profile_facts = observed.get('profileObservation') if isinstance(observed, dict) else None
        shell = observed.get('desktopShell') if isinstance(observed, dict) else None
        observed_session = observed.get('currentSession') if isinstance(observed, dict) else None
        visual = observed.get('visualObservation') if isinstance(observed, dict) else None
        explorer = observed.get('explorerAdmission') if isinstance(observed, dict) else None
        start = observed.get('startEntry') if isinstance(observed, dict) else None
        diagnostics = _preflight_diagnostics(facts, observed, projection)
        try:
            stable_session = current_session() == session
        except Exception:
            stable_session = False
        bound = (not facts.get('stdoutTruncated', False) and not facts.get('stderrTruncated', False)
                    and stable_session and _profile(profile_facts) and profile_facts.get('disposition') == 'empty'
                    and _shell_facts(shell) and shell['shellPresent'] is True and shell['identityVerified'] is True
                    and _session_facts(observed_session) and observed_session['identityVerified'] is True
                    and observed_session['state'] == 'active' and _visual_facts(visual))
        complete = (bound and code == 0 and 'failure' not in facts and not facts.get('timedOut', False)
                    and observed['stage'] == 'startup-ready' and visual['status'] == 'captured'
                    and _start_facts(start) and start['status'] == 'verified'
                    and _explorer_facts(explorer) and explorer['inputStatus'] == 'sent' and explorer['admitted'] is True
                    and explorer['observations'] >= 1 and explorer['explorerForegroundObservations'] >= 1
                    and explorer['lastForegroundIsExplorer'] is True and explorer['lastForegroundWasPresent'] is False
                    and explorer['lastMatchingShellWindows'] == 1
                    and len(observed['inputs']) == 6 and all(event['status'] == 'sent' for event in observed['inputs']))
        if bound:
            # Preserve a confirmed earlier capture even when a later input or
            # observation refuses. Publishing evidence never permits replay.
            for image, key, target in (('inkingAfter', 'desktopImagePath', destination),
                                       ('nextAfter', 'nextImagePath', next_destination),
                                       ('offersAfter', 'offersImagePath', offers_destination),
                                       ('acceptAfter', 'acceptImagePath', accept_destination)):
                if visual[image] is not None and visual[image]['status'] == 'captured':
                    try:
                        _publish_desktop_image(Path(initial[key]), target, visual[image])
                    except (OSError, ValueError):
                        complete = False
        if not complete:
            diagnostics['refusalReason'] = ('preflight-session-changed' if not stable_session else
                                            diagnostics.get('refusalReason', 'privacy-screen-incomplete'))
            failure = PreflightFailure(diagnostics)
            # Keep the original private exception for the owning caller while
            # suppressing its raw text, as the previous immediate refusal did.
            failure.__context__ = invocation_error
            raise failure from None
    return {'ok': True, 'scriptSha256': hashlib.sha256(SCRIPT.encode()).hexdigest(),
            'observationScriptSha256': hashlib.sha256(BACKGROUND_SCRIPT.encode()).hexdigest(),
            'workspaceScriptSha256': hashlib.sha256(WORKSPACE_SCRIPT.encode()).hexdigest(),
            'startupAndReceiptVerified': True, 'desktopAndShellVerified': True,
            'uninitializedProfileReaderVerified': True, 'profileProbe': profile_facts,
            'profileProbeNormalization': normalization, 'privacyScreenCompleted': True,
            'visualObservation': visual, 'desktopInputVerified': True, 'explorerAdmission': explorer,
            'desktopShell': shell, 'currentSession': observed_session, 'startEntry': start,
            'explorerWindowRetainedForGuestTeardown': True, 'fileBindingsVerified': True,
            'helperDiagnostics': diagnostics,
            'scope': 'guarded privacy completion and same-account Explorer admission before installation; no model'}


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


def _native(value, binding):
    return (isinstance(value, dict) and type(value.get('pid')) is int and value['pid'] > 0
            and value.get('session') == binding['session']
            and value.get('accountSid') == binding['accountSid']
            and str(value.get('image', '')).casefold() == binding['executable'].casefold()
            and isinstance(value.get('started'), str) and value['started'].isdigit()
            and int(value['started']) > 0)


def _same_native(left, right):
    return (isinstance(left, dict) and isinstance(right, dict)
            and all(left.get(key) == right.get(key) for key in ('pid', 'session', 'started', 'accountSid'))
            and str(left.get('image', '')).casefold() == str(right.get('image', '')).casefold())


def _profile_facts(value):
    """Closed metadata, including incomplete/refused reads; no names or content."""
    if (not isinstance(value, dict) or set(value) != {
            'disposition', 'expectedOwnerSid', 'ownerSid', 'volume', 'fileId',
            'exists', 'empty', 'plainDirectory', 'finalPathVerified', 'enumerationComplete'}):
        return False
    if (value['disposition'] not in ('unknown', 'absent', 'empty', 'nonempty', 'path-refused', 'owner-refused', 'changed')
            or any(value[key] is not None and type(value[key]) is not bool for key in ('exists', 'empty'))
            or any(type(value[key]) is not bool for key in ('plainDirectory', 'finalPathVerified', 'enumerationComplete'))):
        return False
    for key in ('expectedOwnerSid', 'ownerSid'):
        owner = value[key]
        if owner is None:
            continue
        if not isinstance(owner, str) or not re.fullmatch(r'S-1-[0-9]{1,15}(?:-[0-9]{1,10}){1,15}', owner):
            return False
        if any(str(int(number)) != number or int(number) >= 2**(48 if index == 0 else 32)
               for index, number in enumerate(owner.split('-')[2:])):
            return False
    return all(value[key] is None or isinstance(value[key], str)
               and re.fullmatch(r'0|[1-9][0-9]{0,19}', value[key]) and int(value[key]) < 2**bits
               for key, bits in (('volume', 32), ('fileId', 64)))


def _profile(value):
    """Admit only the native constructor's absent or exact empty directory.

    TokenOwner is the creator's default owner, distinct from the desktop's
    TokenUser. This is not the Python application's private ACL policy.
    """
    if not _profile_facts(value) or value['expectedOwnerSid'] is None:
        return False
    if value['disposition'] == 'absent':
        return (value['exists'] is False
                and all(value[key] is None for key in ('ownerSid', 'volume', 'fileId', 'empty'))
                and all(value[key] is False for key in
                        ('plainDirectory', 'finalPathVerified', 'enumerationComplete')))
    if (value['disposition'] != 'empty' or value['ownerSid'] != value['expectedOwnerSid']
            or not all(value[key] is True for key in
                       ('exists', 'empty', 'plainDirectory', 'finalPathVerified', 'enumerationComplete'))):
        return False
    return value['volume'] is not None and value['fileId'] is not None and int(value['fileId']) > 0


def _baseline(value, binding, purpose, *, verified=True):
    observed = value.get('baseline')
    if (not isinstance(observed, dict)
            or set(observed) != {'kind', 'enumerationComplete', 'processCount', 'registration'}
            or observed.get('enumerationComplete') is not True
            or type(observed.get('processCount')) is not int
            or value.get('baselineObservation') != observed):
        return False
    if observed.get('kind') == 'absent':
        return (purpose == 'entry' and observed['processCount'] == 0
                and observed.get('registration') in {'absent', 'verified'}
                and (_profile(value.get('profile')) and _profile(value.get('profileObservation'))
                     and value['profileObservation'] == value['profile']
                     if observed.get('registration') == 'absent'
                     else value.get('profile') is None and value.get('profileObservation') is None)
                and value.get('background') is None and value.get('backgroundVerified') is False)
    return (observed.get('kind') == 'background' and observed['processCount'] == 1
            and observed.get('registration') == 'verified'
            and value.get('profile') is None and value.get('profileObservation') is None
            and _native(value.get('background'), binding)
            and value.get('backgroundVerified') is verified)


def _read(receipt: Path, binding: dict, purpose: str) -> dict:
    if receipt.stat().st_size > NATIVE_RECEIPT_LIMIT:
        raise RuntimeError("Native entry receipt exceeds its finite bound")
    value = json.loads(receipt.read_text(encoding="utf-8-sig"))
    if (value.get("schema") != 1 or value.get("binding") != binding or value.get("scope") != SCOPE
            or value.get('purpose') != purpose or purpose not in {'entry', 'observe', 'quit'}
            or value.get("cleanupScope") != ([] if purpose == 'observe' else CLEANUP_SCOPE)
            or value.get("scriptSha256") != hashlib.sha256(SCRIPT.encode()).hexdigest()
            or value.get('observationScriptSha256') != hashlib.sha256(BACKGROUND_SCRIPT.encode()).hexdigest()):
        raise RuntimeError("Native entry receipt binding changed")
    if value.get("ok") is True:
        first, native, inputs = value.get("first"), value.get("native"), value.get("inputs")
        valid = (_baseline(value, binding, purpose) and _native(native, binding)
                 and all(value.get(key) is None for key in ('failureKind', 'failureStage', 'failureHResult', 'cleanupFailureKind')))
        if valid and value['baseline']['kind'] == 'background':
            valid = _same_native(value['background'], native)
        elif valid:
            # An absent baseline must lead to a new process born after this
            # receipt's one Explorer activation, never adoption of an older one.
            after = value.get('firstLaunchedAfter')
            valid = (isinstance(after, str) and after.isdigit() and int(after) > 0
                     and int(native['started']) >= int(after))
        if purpose == 'observe':
            if not (valid and inputs == [] and value.get('stage') == 'complete'
                    and value.get('nativeQuitVerified') is False and value.get('cleanupQualified') is False
                    and first is None and value.get('warm') is None):
                raise RuntimeError('Background observation lacks its exact read-only evidence')
            return value
        stages = tuple(item.get("stage") for item in inputs) if isinstance(inputs, list) else ()
        normal_quit = ("quit-open-menu", "quit-command")
        required_inputs = ENTRY_INPUTS if purpose == 'entry' else ENTRY_INPUTS[:6]
        valid = valid and (
            value.get("stage") == "complete" and value.get("nativeQuitVerified") is True
            and value.get("cleanupQualified") is True
            and value.get("nativeProfileRetainedForGuestTeardown") is True
            and isinstance(first, dict) and type(first.get("hwnd")) is int and first["hwnd"] != 0
            and all(isinstance(first.get(key), str) and len(first[key]) == 64
                    and all(char in "0123456789abcdef" for char in first[key])
                    for key in ("workspaceNameSha256", "documentNameSha256"))
            and first.get("pid") == native['pid']
            and (first == value.get('warm') and value.get('sameWindowAndAccessiblePage') is True
                 if purpose == 'entry' else value.get('warm') is None
                 and value.get('sameWindowAndAccessiblePage') is False)
            and stages[:len(required_inputs)] == required_inputs
            and stages[len(required_inputs):] in (normal_quit, normal_quit + ("quit-confirm-stop",))
            and all(item.get("status") == "sent" for item in inputs)
        )
        if not valid:
            raise RuntimeError("Native entry success lacks its ordinary-entry and exit evidence")
    return value


def _installed_binding(shortcut, executable):
    """Read the existing installation/shell owner; never infer registration from a URL."""
    from amplifier_web import windows_consumer_shell as shell
    from amplifier_web.windows_files import current_process_sid
    root = executable.parent.parent.parent
    if executable != root / 'bin/desktop/Amplifier.exe':
        raise ValueError('Expected the installed native entrypoint')
    row = shell._entry_record(root)
    if (row['status'] != 'installed' or shortcut != Path(row['folder']) / 'Amplifier Unified.lnk'
            or shell.registry(root) != shell._typed_registry(row['registry'])):
        raise ValueError('The canonical installed shell registration changed')
    return {'accountSid': current_process_sid(), 'registryKey': 'AmplifierUnified-' + shell.identity(root)}


def _verify_background(binding, native):
    """Private argv stays inside the canonical retained process reader."""
    from amplifier_web.windows_task_runtime import process
    if not _native(native, binding):
        raise ValueError('The background process identity is incomplete')
    expected = subprocess.list2cmdline([binding['executable'], '--background-installation', binding['registryKey']])
    with process(native['pid'], query_only=True, command_line=True) as actual:
        if (actual is None or actual['created'] != native['started']
                or actual['image'].casefold() != binding['executable'].casefold()
                or actual['commandLine'] != expected):
            raise ValueError('The observed process is not the installed background shell')


def _binding(shortcut, executable, session, receipt):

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
               "session": session, **_installed_binding(shortcut, executable)}
    return binding, receipt


def _initial(binding, purpose):
    return {"schema": 1, "binding": binding, "scope": SCOPE, 'purpose': purpose, "ok": False,
              "stage": "not-started", "inputs": [], 'explorerAdmission': None, "native": None, "first": None, "warm": None,
              'background': None, 'backgroundVerified': False,
              'baseline': None, 'baselineObservation': None, 'firstLaunchedAfter': None,
              'profile': None, 'profileObservation': None,
              "nativeQuitVerified": False, "sameWindowAndAccessiblePage": False,
              "failureKind": None, "failureStage": None, "failureHResult": None,
              "cleanupFailureKind": None, "cleanupQualified": False,
              "cleanupScope": [] if purpose == 'observe' else CLEANUP_SCOPE,
              "nativeProfileRetainedForGuestTeardown": None,
              "explorerWindowsRetainedForGuestTeardown": [],
              "scriptSha256": hashlib.sha256(SCRIPT.encode()).hexdigest(),
              'observationScriptSha256': hashlib.sha256(BACKGROUND_SCRIPT.encode()).hexdigest()}


def _save(receipt, result):
    receipt.write_text(json.dumps(result, indent=2), encoding='utf-8')


def _operation(shortcut, executable, session, receipt, purpose, *, observed=None):
    binding, receipt = _binding(shortcut, executable, session, receipt)
    prior = None
    if observed is not None:
        observed = Path(observed)
        if observed == receipt:
            raise ValueError('Keep the read-only observation and action receipts distinct')
        prior = _read(observed, binding, 'observe')
        if prior.get('ok') is not True or prior.get('inputs') != []:
            raise ValueError('Normal Quit requires a completed read-only background observation')
    result = _initial(binding, purpose)
    with receipt.open("x", encoding="utf-8") as output:
        json.dump(result, output, indent=2)
    started = time.monotonic()
    try:
        code, facts = _invoke(BACKGROUND_SCRIPT, receipt, timeout=60)
        result = _read(receipt, binding, purpose)
        result['baselineDiagnostics'] = facts
        if code != 0 or 'failure' in facts or result.get('stage') != 'baseline-observed':
            result.update(ok=False, helperExitCode=code)
            _save(receipt, result)
            return result
        try:
            if not _baseline(result, binding, purpose, verified=False):
                raise ValueError('The observed native baseline is incomplete')
            if result['baseline']['kind'] == 'background':
                _verify_background(binding, result['background'])
            if _installed_binding(Path(binding['shortcut']), Path(binding['executable'])) != {
                    key: binding[key] for key in ('accountSid', 'registryKey')}:
                raise ValueError('The installed registration changed during observation')
            if prior is not None and not _same_native(prior['native'], result['background']):
                raise ValueError('The observed background process was replaced')
        except (OSError, ValueError):
            result.update(failureKind='native-baseline-unconfirmed', failureStage='baseline-observed')
            _save(receipt, result)
            return result
        result.update(backgroundVerified=result['baseline']['kind'] == 'background')
        if purpose == 'observe':
            result.update(ok=True, stage='complete')
            _save(receipt, result)
            return _read(receipt, binding, purpose)
        if observed is not None:
            # Fixture evidence only. One exclusive claim fences another caller
            # using a new output name after this action becomes uncertain.
            with observed.with_name(observed.name + '.quit-claim').open('x', encoding='utf-8') as claim:
                json.dump({'schema': 1, 'receipt': str(receipt), 'native': prior['native']}, claim)
        _save(receipt, result)
        remaining = 900 - (time.monotonic() - started)
        if remaining <= 0:
            raise subprocess.TimeoutExpired('native-entry', 900)
        code, facts = _invoke(SCRIPT, receipt, timeout=remaining)
    except subprocess.TimeoutExpired as error:
        result = _read(receipt, binding, purpose)
        result.update(ok=False, helperTimedOut=True, outcome="unknown",
                      nativeQuitVerified=False, cleanupQualified=False,
                      helperDiagnostics=_closed_diagnostics(getattr(error, 'entry_diagnostics', None)))
        _save(receipt, result)
        return result
    result = _read(receipt, binding, purpose)
    result['helperDiagnostics'] = facts
    if code != 0 or result.get("stage") == "not-started" or 'failure' in facts:
        result["ok"] = False
        result["helperExitCode"] = code
    _save(receipt, result)
    return result


def run(shortcut: Path, executable: Path, session: int, receipt: Path) -> dict:
    """Observed native baseline → Explorer entry → warm reopen → Quit, once."""
    return _operation(shortcut, executable, session, receipt, 'entry')


def _workspace_result(receipt, binding):
    if receipt.stat().st_size > NATIVE_RECEIPT_LIMIT:
        raise RuntimeError('Workspace launch receipt exceeds its finite bound')
    value = json.loads(receipt.read_text(encoding='utf-8-sig'))
    actual = value.get('binding', {})
    digest = actual.get('shortcutSha256')
    expected = {**binding, 'shortcutSha256': digest}
    if (actual != expected or value.get('schema') != 1 or value.get('scope') != WORKSPACE_SCOPE
            or value.get('purpose') != 'workspace-self-test'
            or value.get('scriptSha256') != hashlib.sha256(WORKSPACE_SCRIPT.encode()).hexdigest()):
        raise RuntimeError('Workspace launch binding changed')
    if digest is not None and _file(Path(binding['shortcut']), '.lnk')[1] != digest:
        raise RuntimeError('The owned workspace shortcut changed')
    inputs = value.get('inputs')
    if (not isinstance(inputs, list) or len(inputs) > len(WORKSPACE_INPUTS)
            or any(not isinstance(item, dict) for item in inputs)
            or tuple(item.get('stage') for item in inputs) != WORKSPACE_INPUTS[:len(inputs)]
            or any(item.get('status') != 'sent' for item in inputs[:-1])
            or inputs and inputs[-1].get('status') not in {'planned', 'sent', 'unknown'}):
        raise RuntimeError('Workspace launch input evidence changed')
    if value.get('exited') is True:
        if (not _native(value.get('native'), binding) or type(value.get('exitCode')) is not int
                or not -(2**31) <= value['exitCode'] < 2**32
                or not isinstance(value.get('launchedAfter'), str) or not value['launchedAfter'].isdigit()
                or int(value['native']['started']) < int(value['launchedAfter'])):
            raise RuntimeError('Workspace process exit lacks exact identity')
    foreground = value.get('foreground')
    if foreground is not None and (not _same_native(foreground, value.get('native'))
            or type(foreground.get('hwnd')) is not int or foreground['hwnd'] == 0):
        raise RuntimeError('Workspace foreground identity changed')
    if value.get('ok') is True and not (
            value.get('stage') == 'complete' and value.get('exited') is True and value.get('exitCode') == 0
            and foreground is not None and digest is not None and len(inputs) == len(WORKSPACE_INPUTS)
            and all(item['status'] == 'sent' for item in inputs)
            and all(value.get(key) is None for key in ('failureKind', 'failureStage', 'failureHResult'))):
        raise RuntimeError('Workspace success lacks foreground launch and exit evidence')
    return value


def workspace_self_test(shortcut: Path, executable: Path, session: int, receipt: Path) -> dict:
    """One foreground launch of the unchanged installed synthetic check; no Quit/input retry."""
    binding, receipt = _binding(shortcut, executable, session, receipt)
    with receipt.open('x', encoding='utf-8') as output:
        folder = Path(tempfile.mkdtemp(prefix='workspace-shortcut-', dir=receipt.parent))
        binding.update(installedShortcut=binding['shortcut'], installedShortcutSha256=binding['shortcutSha256'],
                       shortcut=str(folder / 'Amplifier workspace check.lnk'), shortcutSha256=None,
                       argument='--workspace-self-test', workingDirectory=str(executable.parent))
        result = {'schema': 1, 'binding': binding, 'purpose': 'workspace-self-test', 'scope': WORKSPACE_SCOPE,
                  'scriptSha256': hashlib.sha256(WORKSPACE_SCRIPT.encode()).hexdigest(),
                  'ok': False, 'stage': 'not-started', 'inputs': [], 'explorerAdmission': None, 'native': None, 'foreground': None,
                  'launchedAfter': None, 'exited': False, 'exitCode': None, 'shortcutRemoved': False,
                  'failureKind': None, 'failureStage': None, 'failureHResult': None,
                  'explorerWindowsRetainedForGuestTeardown': []}
        json.dump(result, output, indent=2)
    try:
        # Explorer admission has its existing short bounds. The executable gets
        # the same 180 seconds from Enter, observed through its held process handle.
        code, facts = _invoke(WORKSPACE_SCRIPT, receipt, timeout=300)
    except subprocess.TimeoutExpired as error:
        result = _workspace_result(receipt, binding)
        result.update(ok=False, helperTimedOut=True, outcome='unknown',
                      helperDiagnostics=_closed_diagnostics(getattr(error, 'entry_diagnostics', None)))
        _save(receipt, result)
        return result  # Retain shortcut/owner evidence; never kill the native process.
    result = _workspace_result(receipt, binding)
    result['helperDiagnostics'] = facts
    if code != 0 or 'failure' in facts:
        result.update(ok=False, helperExitCode=code)
    # No tree walk: remove only our exact shortcut after an observed exit, or a
    # confirmed helper refusal before its launch input. Unknown launch stays held.
    launched = any(item['stage'] == WORKSPACE_INPUTS[-1] for item in result['inputs'])
    if result['exited'] or not launched:
        path = Path(binding['shortcut'])
        try:
            if path.exists():
                if result['binding']['shortcutSha256'] is None:
                    raise RuntimeError('Incomplete owned shortcut creation remains unconfirmed')
                path.unlink()
            folder.rmdir()
            result['shortcutRemoved'] = True
        except (OSError, RuntimeError):
            result.update(ok=False, shortcutCleanupUnconfirmed=True)
    result['ok'] = result['ok'] and result['shortcutRemoved']
    _save(receipt, result)
    return result


def observe_background(shortcut: Path, executable: Path, session: int, receipt: Path) -> dict:
    """Read only: exact installed background identity and registration, no input."""
    return _operation(shortcut, executable, session, receipt, 'observe')


def quit_owned(shortcut: Path, executable: Path, session: int, receipt: Path, *, observed: Path) -> dict:
    """Reveal once through Explorer, then normal Quit; never repeat warm entry."""
    return _operation(shortcut, executable, session, receipt, 'quit', observed=observed)


def cleanup_input_safe(receipts, *, current: dict | None = None) -> bool:
    """Pure prior-action gate; a completed earlier Quit permits a new process.

    Any existing failed/incomplete/unreadable action is held, even before input.
    The caller rechecks after its fresh observation with current=record['native']
    to refuse a process that an earlier receipt claimed had exited.
    """
    for path in map(Path, receipts):
        if not os.path.lexists(path):
            continue
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > NATIVE_RECEIPT_LIMIT:
                return False
            row = json.loads(path.read_text(encoding='utf-8-sig'))
            if row.get('purpose') not in {'entry', 'quit'}:
                return False
            value = _read(path, row['binding'], row['purpose'])
            if (value.get('ok') is not True or value.get('helperTimedOut') is True
                    or value.get('outcome') == 'unknown' or value.get('helperExitCode', 0) != 0
                    or 'failure' in value.get('helperDiagnostics', {})
                    or current is not None and (not _native(current, row['binding'])
                                                or _same_native(current, value['native']))):
                return False
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
            return False
    return True
