; Native shell. The shared zipapp owns online or complete-media installation.
#include "selection.iss"

[Setup]
AppId={{87D5A950-DF01-46D3-8C0B-7E7099DBB488}
AppName=Amplifier
AppVersion={#BootstrapVersion}
AppPublisher=Amplifier contributors
AppPublisherURL=https://github.com/microsoft/amplifier-unified
CreateAppDir=no
Uninstallable=no
PrivilegesRequired=lowest
ArchitecturesAllowed={#AllowedArchitecture}
MinVersion=10.0.22000
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableWelcomePage=yes
DisableReadyPage=no
WizardStyle=modern
SetupIconFile=amplifier-windows.ico
ArchiveExtraction=full
OutputDir=output
OutputBaseFilename=AmplifierSetup-{#BootstrapVersion}-{#Target}
SetupLogging=yes
#ifdef BootstrapSignTool
SignTool={#BootstrapSignTool}
#endif

[Messages]
ReadyLabel1=Install or repair Amplifier on this computer.

[Files]
Source: "bootstrap.pyz"; DestDir: "{tmp}"; Flags: ignoreversion
Source: "notices\*"; DestDir: "{tmp}\notices"; Flags: ignoreversion recursesubdirs createallsubdirs
#ifdef HostArchiveSHA256
Source: "host.zip"; DestDir: "{tmp}"; Flags: ignoreversion nocompression
#else
Source: "{#PythonURL}"; DestDir: "{tmp}"; DestName: "python.tar.gz"; ExternalSize: {#PythonSize}; Hash: "{#PythonSHA256}"; Flags: external download ignoreversion
#endif

#ifdef DesktopManifestSHA256
Source: "native\*"; DestDir: "{tmp}\native"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "MicrosoftEdgeWebview2Setup.exe"; DestDir: "{tmp}"; Flags: ignoreversion
#endif

[Code]
var
  SetupFailed: Boolean;
#ifdef HostArchiveSHA256
  IncludedHostFolder: String;
#endif

function GetLongPathNameW(ShortPath, LongPath: String; BufferSize: Cardinal): Cardinal;
  external 'GetLongPathNameW@kernel32.dll stdcall';

function SetupSourcePath(Relative: String): String;
var Size: Cardinal;
begin
  // Expand only Inno's extracted source spelling, never a person's data path.
  // The backend still verifies the directory, its ancestors and inventory.
  SetLength(Result, 32768);
  Size := GetLongPathNameW(ExpandConstant('{tmp}\') + Relative, Result, Length(Result));
  if (Size = 0) or (Size >= Cardinal(Length(Result))) then
    RaiseException('Setup could not read its extracted software.');
  SetLength(Result, Size);
end;

function TakeField(var Text, Value: String; Separator: String): Boolean;
var At: Integer;
begin
  At := Pos(Separator, Text);
  Result := At > 0;
  if Result then begin
    Value := Copy(Text, 1, At - 1);
    Delete(Text, 1, At);
  end;
end;

function Identifier(Value: String): Boolean;
var Index: Integer;
begin
  Result := False;
  if Length(Value) = 0 then Exit;
  for Index := 1 to Length(Value) do
    if Pos(Value[Index], 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_') = 0 then
      if (Index = 1) or (Pos(Value[Index], '0123456789') = 0) then Exit;
  Result := True;
end;

function CodeLocation(Value: String): Boolean;
var ModuleName, FunctionName, Part: String; Index: Integer;
begin
  Result := Value = '-';
  if Result then Exit;
  if Length(Value) > 240 then Exit;
  if not TakeField(Value, ModuleName, ':') then Exit;
  if not TakeField(Value, FunctionName, ':') then Exit;
  if (not Identifier(FunctionName)) or (Length(Value) < 1) or (Length(Value) > 7) then Exit;
  for Index := 1 to Length(Value) do
    if Pos(Value[Index], '0123456789') = 0 then Exit;
  // Only the canonical serializer's code identity, never a file or source line.
  ModuleName := ModuleName + '.';
  if not TakeField(ModuleName, Part, '.') then Exit;
  if (Part <> 'amplifier_web') and (Part <> 'amplifier_foundation') and (Part <> 'amplifier_core') then Exit;
  while ModuleName <> '' do begin
    if not TakeField(ModuleName, Part, '.') then Exit;
    if not Identifier(Part) then Exit;
  end;
  Result := True;
end;

function FailureLine(Line: String): Boolean;
var Value: String;
begin
  Result := False;
  if Length(Line) > 384 then Exit;
  if not TakeField(Line, Value, '|') then Exit;
  if Value <> 'AmplifierSetupFailure' then Exit;
  if not TakeField(Line, Value, '|') then Exit;
  if (Value = '') or (Pos('|' + Value + '|', '|validate|resolve|prepare|discover|plan|confirm|install|result-write|') = 0) then Exit;
  if not TakeField(Line, Value, '|') then Exit;
  if (Value = '') or (Pos('|' + Value + '|', '{#FailureErrorTypes}') = 0) then Exit;
  if not TakeField(Line, Value, '|') then Exit;
  if (Value = '') or (Pos('|' + Value + '|', '{#FailureOSCodes}') = 0) then Exit;
  Result := CodeLocation(Line);
end;

function GetCustomSetupExitCode: Integer;
begin
  Result := 0;
  if SetupFailed then Result := 1;
end;

function HasParameter(Name: String): Boolean;
var Index: Integer;
begin
  Result := False;
  for Index := 1 to ParamCount do
    if CompareText(ParamStr(Index), '/' + Name) = 0 then Result := True;
end;

function SetupArguments: String;
var Channel: String;
begin
  Result := '-I -B "' + ExpandConstant('{tmp}\bootstrap.pyz') + '" --yes --repair --result-file "' +
    ExpandConstant('{tmp}\amplifier-setup-result.json') + '"';
  Channel := ExpandConstant('{param:CHANNEL|}');
  if Channel <> '' then Result := Result + ' --channel ' + Channel;
#ifdef HostArchiveSHA256
  Result := Result + ' --host-archive "' + SetupSourcePath('host.zip') + '"' +
    ' --host-archive-sha256 {#HostArchiveSHA256} --host-manifest-sha256 {#HostManifestSHA256}';
#endif
#ifdef DesktopManifestSHA256
  Result := Result + ' --windows-desktop "' + SetupSourcePath('native') + '" --windows-desktop-sha256 {#DesktopManifestSHA256}';
#endif
  if HasParameter('NOOPEN') then Result := Result + ' --no-open';
  if HasParameter('NOSTART') then Result := Result + ' --no-start';
end;

function InitializeSetup: Boolean;
var Channel: String;
begin
  Channel := ExpandConstant('{param:CHANNEL|}');
#ifdef HostArchiveSHA256
  Result := Channel = '';
  if not Result then
    MsgBox('This package includes its software and keeps your update channel. You can change the channel later in Settings.', mbError, MB_OK);
#else
  Result := (Channel = '') or (Channel = 'recommended') or
    (Channel = 'preview') or (Channel = 'experimental');
  if not Result then
    MsgBox('Choose recommended, preview or experimental for the update channel.', mbError, MB_OK);
#endif
end;

function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo,
  MemoTypeInfo, MemoComponentsInfo, MemoGroupInfo, MemoTasksInfo: String): String;
begin
  Result := 'Your chats and settings stay in place.' + NewLine + NewLine +
#ifdef HostArchiveSHA256
    'This package includes the software needed for setup. No downloads are required.' + NewLine + NewLine +
#endif
    'Setup keeps your current update channel. New installations use Recommended.' + NewLine + NewLine +
    'Amplifier may close while setup replaces the required software.';
end;

procedure PreparePython;
#ifdef HostArchiveSHA256
var HostArchive, HostFolder: String;
begin
  HostArchive := SetupSourcePath('host.zip');
  // The producer validated every original archive member. Bind those same
  // bytes before Inno extracts anything whose interpreter will execute.
  if CompareText(GetSHA256OfFile(HostArchive), '{#HostArchiveSHA256}') <> 0 then
    RaiseException('The included software changed. Obtain an intact setup package.');
  HostFolder := ExpandConstant('{tmp}\included-host');
  if DirExists(HostFolder) or FileExists(HostFolder) then
    RaiseException('Setup needs a new folder for its included software.');
  if not ForceDirectories(HostFolder) then
    RaiseException('Setup could not prepare its included software folder.');
  // Only filesystem access uses the extended spelling. The ordinary source
  // paths still go to the backend, which owns identity and payload validation.
  // No machine-wide long-path policy or shorter temporary root is required.
  HostFolder := SetupSourcePath('included-host');
  if Copy(HostFolder, 1, 2) = '\\' then
    IncludedHostFolder := '\\?\UNC\' + Copy(HostFolder, 3, Length(HostFolder) - 2)
  else
    IncludedHostFolder := '\\?\' + HostFolder;
  ExtractArchive(HostArchive, IncludedHostFolder, '', True, nil);
end;
#else
var ArchiveFolder, TarFile: String; Entry: TFindRec;
begin
  ArchiveFolder := ExpandConstant('{tmp}\python-archive');
  if not ForceDirectories(ArchiveFolder) then RaiseException('Setup could not prepare its interpreter folder.');
  // The gzip header may retain the publisher's original tar filename.
  ExtractArchive(ExpandConstant('{tmp}\python.tar.gz'), ArchiveFolder, '', True, nil);
  if not FindFirst(ArchiveFolder + '\*.tar', Entry) then
    RaiseException('The interpreter download did not contain its archive.');
  try
    TarFile := ArchiveFolder + '\' + Entry.Name;
    if ((Entry.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0) or FindNext(Entry) then
      RaiseException('The interpreter download has an unexpected archive layout.');
  finally
    FindClose(Entry);
  end;
  ExtractArchive(TarFile, ExpandConstant('{tmp}'), '', True, nil);
end;
#endif

#ifdef HostArchiveSHA256
procedure DeinitializeSetup;
var Removed: Boolean;
begin
  if IncludedHostFolder = '' then Exit;
  // Inno's normal temporary-directory cleanup uses an ordinary path. Remove
  // only this invocation's newly created payload with the same long-path form
  // used to extract it, including after a partial extraction failure.
  Removed := DelTree(IncludedHostFolder, True, True, True);
  Log('AmplifierSetupCleanup|included-host|' + IntToStr(Ord(Removed)));
end;
#endif

#ifdef DesktopManifestSHA256
procedure PrepareWebView;
var ExitCode: Integer;
begin
  if not Exec(ExpandConstant('{tmp}\native\Amplifier.exe'), '--webview2-status',
      ExpandConstant('{tmp}\native'), SW_HIDE, ewWaitUntilTerminated, ExitCode) then
    RaiseException('Setup could not check the Amplifier window runtime.');
  if ExitCode = 0 then Exit;
  WizardForm.StatusLabel.Caption := 'Preparing the Amplifier window...';
  if CompareText(GetSHA256OfFile(ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe')), '{#WebViewSHA256}') <> 0 then
    RaiseException('The included window installer changed. Obtain an intact setup package.');
  if (not Exec(ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe'), '/silent /install',
      ExpandConstant('{tmp}'), SW_HIDE, ewWaitUntilTerminated, ExitCode)) or (ExitCode <> 0) then
#ifdef HostArchiveSHA256
    RaiseException('The included Microsoft Edge WebView2 installer could not finish. Check its installation result before running Setup again.');
#else
    RaiseException('Microsoft Edge WebView2 could not finish installing. Check your connection and run Setup again.');
#endif
  if (not Exec(ExpandConstant('{tmp}\native\Amplifier.exe'), '--webview2-status',
      ExpandConstant('{tmp}\native'), SW_HIDE, ewWaitUntilTerminated, ExitCode)) or (ExitCode <> 0) then
    RaiseException('Microsoft Edge WebView2 is not ready. Run Setup again after its installation finishes.');
end;
#endif

procedure CurStepChanged(CurStep: TSetupStep);
var ExitCode, Index: Integer; Output: TExecOutput; Started, CaptureError: Boolean; Phase: String;
begin
  if CurStep <> ssPostInstall then Exit;
  // An exception in this callback must not leave a successful Setup exit code.
  SetupFailed := True;
  Started := False;
  CaptureError := False;
  ExitCode := 0;
  Phase := 'prepare-python';
  try
    WizardForm.StatusLabel.Caption := 'Preparing Amplifier setup...';
    // The complete package uses its included interpreter. Online setup keeps
    // the ordinary hash-checked interpreter download and extraction.
    PreparePython;
#ifdef DesktopManifestSHA256
    Phase := 'prepare-webview';
    PrepareWebView;
#endif
    Phase := 'bootstrap';
    WizardForm.StatusLabel.Caption := 'Setting up Amplifier...';
#ifdef HostArchiveSHA256
    Started := ExecAndCaptureOutput(ExpandConstant('{tmp}\included-host\python\python.exe'),
#else
    Started := ExecAndCaptureOutput(ExpandConstant('{tmp}\python\python.exe'),
#endif
      SetupArguments, ExpandConstant('{tmp}'), SW_HIDE,
      ewWaitUntilTerminated, ExitCode, Output);
    CaptureError := Output.Error;
    if (not Started) or (ExitCode <> 0) or CaptureError then begin
      // Only one strictly validated projection survives temporary-file cleanup.
      // Never copy raw stdout/stderr, result JSON or messages into the Setup log.
      if Started and (not CaptureError) then
        for Index := 0 to GetArrayLength(Output.StdErr) - 1 do
          if FailureLine(Output.StdErr[Index]) then begin
            Log(Output.StdErr[Index]);
            Break;
          end;
      // Inno also logs message-box text, including suppressed messages.
      SuppressibleMsgBox('Amplifier setup did not finish. For help, share the Setup log.', mbError, MB_OK, IDOK);
      RaiseException('Amplifier setup did not complete.');
    end;
    SetupFailed := False;
  finally
    Log('AmplifierSetupWrapper|' + Phase + '|' + IntToStr(Ord(Started)) + '|' +
      IntToStr(ExitCode) + '|' + IntToStr(Ord(CaptureError)));
  end;
end;
