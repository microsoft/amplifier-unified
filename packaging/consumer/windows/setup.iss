; Small native shell. The shared zipapp owns release choice and installation.
#include "selection.iss"

[Setup]
AppId={{87D5A950-DF01-46D3-8C0B-7E7099DBB488}
AppName=Amplifier Setup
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
DisableWelcomePage=no
WizardStyle=modern
SetupIconFile=amplifier-windows.ico
ArchiveExtraction=full
OutputDir=output
OutputBaseFilename=AmplifierSetup-{#BootstrapVersion}-{#Target}
SetupLogging=yes
#ifdef BootstrapSignTool
SignTool={#BootstrapSignTool}
#endif

[Files]
Source: "bootstrap.pyz"; DestDir: "{tmp}"; Flags: ignoreversion
Source: "notices\*"; DestDir: "{tmp}\notices"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#PythonURL}"; DestDir: "{tmp}"; DestName: "python.tar.gz"; ExternalSize: {#PythonSize}; Hash: "{#PythonSHA256}"; Flags: external download ignoreversion

#ifdef DesktopManifestSHA256
Source: "native\*"; DestDir: "{tmp}\native"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "MicrosoftEdgeWebview2Setup.exe"; DestDir: "{tmp}"; Flags: ignoreversion
#endif

[Code]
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
#ifdef DesktopManifestSHA256
  Result := Result + ' --windows-desktop "' + ExpandConstant('{tmp}\native') + '" --windows-desktop-sha256 {#DesktopManifestSHA256}';
#endif
  if HasParameter('NOOPEN') then Result := Result + ' --no-open';
  if HasParameter('NOSTART') then Result := Result + ' --no-start';
end;

function InitializeSetup: Boolean;
var Channel: String;
begin
  Channel := ExpandConstant('{param:CHANNEL|}');
  Result := (Channel = '') or (Channel = 'recommended') or
    (Channel = 'preview') or (Channel = 'experimental');
  if not Result then
    MsgBox('Choose recommended, preview or experimental for the update channel.', mbError, MB_OK);
end;

procedure InitializeWizard;
begin
  WizardForm.WelcomeLabel2.Caption :=
    'Install or repair Amplifier, keeping your chats and settings.' + #13#10#13#10 +
    'Setup downloads the current compatible release. It keeps an existing installation''s update channel; new installations use Recommended.';
end;

procedure PreparePython;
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

#ifdef DesktopManifestSHA256
procedure PrepareWebView;
var ExitCode: Integer;
begin
  if not Exec(ExpandConstant('{tmp}\native\Amplifier.exe'), '--webview2-status',
      ExpandConstant('{tmp}\native'), SW_HIDE, ewWaitUntilTerminated, ExitCode) then
    RaiseException('Setup could not check the Amplifier window runtime.');
  if ExitCode = 0 then Exit;
  WizardForm.StatusLabel.Caption := 'Preparing the Amplifier window...';
  if (not Exec(ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe'), '/silent /install',
      ExpandConstant('{tmp}'), SW_HIDE, ewWaitUntilTerminated, ExitCode)) or (ExitCode <> 0) then
    RaiseException('Microsoft Edge WebView2 could not finish installing. Check your connection and run Setup again.');
  if (not Exec(ExpandConstant('{tmp}\native\Amplifier.exe'), '--webview2-status',
      ExpandConstant('{tmp}\native'), SW_HIDE, ewWaitUntilTerminated, ExitCode)) or (ExitCode <> 0) then
    RaiseException('Microsoft Edge WebView2 is not ready. Run Setup again after its installation finishes.');
end;
#endif

procedure CurStepChanged(CurStep: TSetupStep);
var ExitCode, Index: Integer; Output: TExecOutput; Started: Boolean; Message: String;
begin
  if CurStep <> ssPostInstall then Exit;
  WizardForm.StatusLabel.Caption := 'Preparing Amplifier setup...';
  // Inno's ordinary extractor handles each compression layer. The download's
  // ExternalSize is its compressed size, never a guessed extracted size.
  PreparePython;
#ifdef DesktopManifestSHA256
  PrepareWebView;
#endif
  WizardForm.StatusLabel.Caption := 'Setting up Amplifier...';
  Started := ExecAndCaptureOutput(ExpandConstant('{tmp}\python\python.exe'),
    SetupArguments, ExpandConstant('{tmp}'), SW_HIDE,
    ewWaitUntilTerminated, ExitCode, Output);
  if (not Started) or (ExitCode <> 0) or Output.Error then begin
    // Do not copy product output into the potentially shared installer log.
    Message := 'Amplifier setup did not finish. Check the saved setup operation before trying again.';
    if Started and (not Output.Error) then
      for Index := 0 to GetArrayLength(Output.StdOut) - 1 do
        if (Length(Output.StdOut[Index]) > 0) and (Length(Output.StdOut[Index]) < 2048) then
          Message := Output.StdOut[Index];
    SuppressibleMsgBox(Message, mbError, MB_OK, IDOK);
    RaiseException('Amplifier setup did not complete.');
  end;
end;
