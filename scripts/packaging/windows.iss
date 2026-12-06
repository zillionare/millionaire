#ifndef Payload
  #error Payload must name the tested standalone payload directory
#endif
#ifndef OutputDir
  #error OutputDir must name an external build directory
#endif
#ifndef AppVersion
  #error AppVersion must match package metadata
#endif
[Setup]
AppId={{D87B676D-DC50-4E39-8DC4-120A9303E77B}
AppName=Millionaire
AppVersion={#AppVersion}
DefaultDirName={autopf}\Millionaire
DefaultGroupName=Millionaire
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
Compression=lzma2
SolidCompression=yes
OutputBaseFilename=millionaire-{#AppVersion}-windows-x64
OutputDir={#OutputDir}
UninstallDisplayName=Millionaire
CloseApplications=yes
RestartApplications=no

[Files]
Source: "{#Payload}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; The candidate runtime is extracted to a temp staging dir BEFORE {app} is
; overwritten, so the preflight can judge the profile with the successor code
; rather than the still-installed previous runtime.
Source: "{#Payload}\runtime\*"; DestDir: "{tmp}\millionaire-candidate\runtime"; Flags: dontcopy recursesubdirs createallsubdirs

[Dirs]
Name: "{commonappdata}\Millionaire"; Permissions: admins-full system-full
Name: "{commonappdata}\Millionaire-Status"; Permissions: users-readexec admins-full system-full

[Icons]
Name: "{group}\Millionaire Controller"; Filename: "{app}\MillionaireTray.exe"; WorkingDir: "{app}"
Name: "{commondesktop}\Millionaire"; Filename: "{app}\MillionaireTray.exe"; WorkingDir: "{app}"
Name: "{commonstartup}\Millionaire"; Filename: "{app}\MillionaireTray.exe"; WorkingDir: "{app}"

[Run]
Filename: "{app}\MillionaireTray.exe"; Flags: nowait runasoriginaluser; Check: ShouldLaunchTray

[UninstallRun]
Filename: "{app}\MillionaireTray.exe"; Parameters: "--quit"; Flags: runhidden waituntilterminated; RunOnceId: "QuitMillionaireTray"
Filename: "{app}\runtime\python.exe"; Parameters: "-m quantide.cli service stop"; Flags: runhidden waituntilterminated; RunOnceId: "StopMillionaireService"
Filename: "{app}\runtime\python.exe"; Parameters: "-m quantide.cli service uninstall"; Flags: runhidden waituntilterminated; RunOnceId: "UninstallMillionaireService"

[Code]
var
  ServiceInstallFailed: Boolean;

function GetCustomSetupExitCode(): Integer;
begin
  if ServiceInstallFailed then Result := 10 else Result := 0;
end;

function ShouldLaunchTray(): Boolean;
begin
  Result := not ServiceInstallFailed;
end;

function RunCandidateHelper(Parameters: String): Integer;
var
  ExitCode: Integer;
  Python: String;
begin
  // Run the preflight from the staged *candidate* runtime, not the still-
  // installed previous runtime under {app}.
  Result := -1;
  Python := ExpandConstant('{tmp}\millionaire-candidate\runtime\python.exe');
  if not FileExists(Python) then
    Exit;
  if not Exec(Python, '-m quantide.service.windows_upgrade ' + Parameters,
    '', SW_HIDE, ewWaitUntilTerminated, ExitCode) then
    Exit;
  Result := ExitCode;
end;

function RunRuntimeHelper(Parameters: String): Integer;
var
  ExitCode: Integer;
begin
  Result := -1;
  if not Exec(ExpandConstant('{app}\runtime\python.exe'),
    '-m quantide.service.windows_upgrade ' + Parameters, '', SW_HIDE,
    ewWaitUntilTerminated, ExitCode) then
    Exit;
  Result := ExitCode;
end;

function GetWinswConfigPath(): String;
begin
  // The WinSW job the running service uses; the resolver reads its profile
  // roots instead of assuming {commonappdata}\Millionaire\config.
  Result := ExpandConstant('{app}\millionaire-service.xml');
end;

function GetHandoffPath(): String;
begin
  // Same-round handoff: the preflight records the verified pair and prepared
  // XML identity here, and postinstall re-registration requires that exact
  // record instead of re-deriving the pair from a possibly swapped XML/env.
  Result := ExpandConstant('{app}\millionaire-upgrade-handoff.json');
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExitCode: Integer;
  CheckCode: Integer;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\runtime\python.exe')) then begin
    // Stage the candidate runtime, then run the read-only check with it BEFORE
    // the tray is quit, the service is stopped or any file is overwritten. The
    // candidate judges the profile the existing WinSW job actually selects.
    ExtractTemporaryFiles('{tmp}\millionaire-candidate\runtime\*');
    CheckCode := RunCandidateHelper('prepare --service-xml "' +
      GetWinswConfigPath() + '" --candidate-python "' +
      ExpandConstant('{tmp}\millionaire-candidate\runtime\python.exe') + '"' +
      ' --handoff "' + GetHandoffPath() + '"');
    if CheckCode <> 0 then begin
      Result := 'The upgrade check did not allow an in-place upgrade; the ' +
        'existing installation, tray and service were left unchanged. ' +
        'See the setup log.';
      Exit;
    end;
  end;
  if FileExists(ExpandConstant('{app}\MillionaireTray.exe')) then
    if not Exec(ExpandConstant('{app}\MillionaireTray.exe'), '--quit', '',
      SW_HIDE, ewWaitUntilTerminated, ExitCode) or (ExitCode <> 0) then begin
      Result := 'Unable to close the existing tray controller.';
      Exit;
    end;
  if FileExists(ExpandConstant('{app}\runtime\python.exe')) then begin
    if not Exec(ExpandConstant('{app}\runtime\python.exe'),
      '-m quantide.cli service stop', '', SW_HIDE, ewWaitUntilTerminated, ExitCode) then
      Result := 'Unable to stop the existing service. Stop it before upgrading.'
    else if ExitCode <> 0 then
      Result := 'The existing service could not be stopped. Check its service logs.';
  end;
end;

procedure RunServiceChecked(Action: String);
var
  ExitCode: Integer;
begin
  if not Exec(ExpandConstant('{app}\runtime\python.exe'),
    '-m quantide.cli service ' + Action, '', SW_HIDE, ewWaitUntilTerminated, ExitCode) then
    RaiseException('Unable to execute service command: ' + Action);
  if ExitCode <> 0 then
    RaiseException('Service command failed: ' + Action + '. Check the service logs.');
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  HealthCode: Integer;
begin
  if CurStep = ssPostInstall then begin
    ServiceInstallFailed := True;
    RunServiceChecked('install');
    RunServiceChecked('start');
    // Strict, version-aware health from the runtime that actually started; a
    // reachable port is not success. Failure keeps the install marked failed.
    HealthCode := RunRuntimeHelper('activate --service-xml "' +
      GetWinswConfigPath() + '"');
    if HealthCode <> 0 then
      RaiseException('The installed service did not pass the strict health check.');
    ServiceInstallFailed := False;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
    if not UninstallSilent then
      if MsgBox('Delete all Millionaire settings, account databases and market data?',
        mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(ExpandConstant('{commonappdata}\Millionaire'), True, True, True);
end;
