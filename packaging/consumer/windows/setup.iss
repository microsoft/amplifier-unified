; Small native shell. The shared zipapp owns release choice and installation.
#include "selection.iss"

[Setup]
AppId={{87D5A950-DF01-46D3-8C0B-7E7099DBB488}
AppName=Amplifier Setup
AppVersion={#BootstrapVersion}
AppPublisher=Amplifier contributors
AppPublisherURL=https://github.com/microsoft/amplifier-unified
DefaultDirName={localappdata}\Programs\Amplifier Setup
PrivilegesRequired=lowest
ArchitecturesAllowed={#AllowedArchitecture}
MinVersion=10.0.22000
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableWelcomePage=no
WizardStyle=modern
ArchiveExtraction=full
OutputDir=output
OutputBaseFilename=AmplifierSetup-{#BootstrapVersion}-{#Target}
UninstallDisplayName=Amplifier Setup
UninstallDisplayIcon={app}\python\python.exe
SetupLogging=yes
#ifdef BootstrapSignTool
SignTool={#BootstrapSignTool}
SignedUninstaller=yes
#endif

[Files]
Source: "bootstrap.pyz"; DestDir: "{app}"; Flags: ignoreversion
Source: "notices\*"; DestDir: "{app}\notices"; Flags: ignoreversion recursesubdirs createallsubdirs
; The standard archive extractor handles one compression layer at a time.
Source: "{#PythonURL}"; DestDir: "{tmp}"; DestName: "python.tar.gz"; ExternalSize: {#PythonSize}; Hash: "{#PythonSHA256}"; Flags: external download extractarchive ignoreversion
Source: "{tmp}\python.tar"; DestDir: "{app}"; ExternalSize: {#PythonSize}; Flags: external extractarchive ignoreversion recursesubdirs createallsubdirs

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
  Result := '-I -B "' + ExpandConstant('{app}\bootstrap.pyz') + '" --yes --repair --result-file "' +
    ExpandConstant('{tmp}\amplifier-setup-result.json') + '"';
  Channel := ExpandConstant('{param:CHANNEL|}');
  if Channel <> '' then Result := Result + ' --channel ' + Channel;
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

procedure CurStepChanged(CurStep: TSetupStep);
var ExitCode, Index: Integer; Output: TExecOutput; Started: Boolean; Message: String;
begin
  if CurStep <> ssPostInstall then Exit;
  WizardForm.StatusLabel.Caption := 'Setting up Amplifier...';
  Started := ExecAndCaptureOutput(ExpandConstant('{app}\python\python.exe'),
    SetupArguments, ExpandConstant('{app}'), SW_HIDE,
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
