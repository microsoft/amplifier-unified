; Diagnostic only: reproduce Inno's captured process launch, never run Setup.
[Setup]
AppId={{719F6C81-FD5A-4620-9D92-2382AA2CC956}
AppName=Amplifier startup observation
AppVersion=1
CreateAppDir=no
Uninstallable=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
MinVersion=10.0.22000
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableWelcomePage=no
WizardStyle=modern
OutputBaseFilename=AmplifierStartupObservation
SetupLogging=no

[Files]
Source: "consumer_inno_startup.py"; DestDir: "{tmp}"; Flags: ignoreversion

[Code]
var Interpreter, InterpreterHash, Input, InputHash: String;

function InitializeSetup: Boolean;
begin
  Interpreter := ExpandConstant('{param:PYTHON|}');
  InterpreterHash := ExpandConstant('{param:PYTHONSHA256|}');
  Input := ExpandConstant('{param:INPUT|}');
  InputHash := ExpandConstant('{param:INPUTSHA256|}');
  Result := (Interpreter <> '') and (Input <> '') and (Length(InputHash) = 64) and
    (Length(InterpreterHash) = 64) and
    (Pos('"', Interpreter) = 0) and (Pos('"', Input) = 0) and
    FileExists(Interpreter) and FileExists(Input);
  if Result then Result := CompareText(GetSHA256OfFile(Input), InputHash) = 0;
  if Result then Result := CompareText(GetSHA256OfFile(Interpreter), InterpreterHash) = 0;
end;

procedure InitializeWizard;
begin
  WizardForm.WelcomeLabel2.Caption :=
    'Observe one Python startup. This does not install, repair, start or update Amplifier.';
end;

procedure CurStepChanged(CurStep: TSetupStep);
var ExitCode: Integer; Output: TExecOutput; Started: Boolean; Arguments: String;
begin
  if CurStep <> ssPostInstall then Exit;
  if (CompareText(GetSHA256OfFile(Input), InputHash) <> 0) or
     (CompareText(GetSHA256OfFile(Interpreter), InterpreterHash) <> 0) then
    RaiseException('The diagnostic inputs changed. Nothing was started.');
  Arguments := '-I -B "' + ExpandConstant('{tmp}\consumer_inno_startup.py') +
    '" --input "' + Input + '" --input-sha256 ' + InputHash + ' --phase entry';
  Started := ExecAndCaptureOutput(Interpreter, Arguments, ExpandConstant('{tmp}'),
    SW_HIDE, ewWaitUntilTerminated, ExitCode, Output);
  if (not Started) or (ExitCode <> 0) or Output.Error then
    RaiseException('Startup observation did not pass. Its private result was retained.');
end;
