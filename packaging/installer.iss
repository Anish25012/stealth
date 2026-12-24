; Windows installer. Per-user, so no administrator rights are needed.
; Built by packaging/build.py, which passes AppVersion and SourceDir.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\Stealth"
#endif

[Setup]
AppId={{6F2B8D44-1C7E-4E0B-9A53-5D2E0C7B9A11}
AppName=Stealth
AppVersion={#AppVersion}
AppVerName=Stealth {#AppVersion}
AppPublisher=Stealth contributors
AppPublisherURL=https://github.com/Anish25012/stealth
AppSupportURL=https://github.com/Anish25012/stealth/issues
DefaultDirName={localappdata}\Programs\Stealth
DefaultGroupName=Stealth
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=Stealth-{#AppVersion}-windows-setup
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\Stealth.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Lets the installer close a running Stealth before replacing its files.
CloseApplications=yes

[Tasks]
Name: "desktopicon"; Description: "Put a shortcut on the desktop"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Stealth"; Filename: "{app}\Stealth.exe"
Name: "{userdesktop}\Stealth"; Filename: "{app}\Stealth.exe"; Tasks: desktopicon

[Registry]
; "Start with Windows" is switched on from inside the app (it writes this value). Writing nothing
; here, but marking the value, makes uninstalling remove it.
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "Stealth"; Flags: uninsdeletevalue

[UninstallRun]
; A running copy holds its files open, so ask it to quit before they're removed.
Filename: "{app}\Stealth.exe"; Parameters: "--quit"; Flags: runhidden waituntilterminated; RunOnceId: "QuitStealth"

[Run]
Filename: "{app}\Stealth.exe"; Description: "Open Stealth now"; Flags: nowait postinstall skipifsilent

; Your profiles and evidence live in %LOCALAPPDATA%\Stealth and are never removed by uninstalling.
; Deleting them is a deliberate step inside the app.

[Code]
// "Run as administrator" -------------------------------------------------------------------
// Stealth installs for one person, into their own folders, and needs no administrator rights.
// Run as administrator it still installs there, but Windows then wants an administrator
// whenever it is removed ("This installation can only be uninstalled by a user with
// administrative privileges"), and the copy it opens at the end runs as administrator and
// makes the data folder as one. So say so, and stop.
//
// Only a process that was raised on purpose is refused: elevation type 2, "full". Where every
// program runs as administrator anyway (User Account Control switched off, or the built-in
// Administrator account), the type is 1: there is nothing else the person could do, and the
// uninstaller runs the same way. (Not covered: User Account Control switched on afterwards.)
const
  TOKEN_QUERY = $0008;
  TOKEN_ELEVATION_TYPE = 18;
  ELEVATION_FULL = 2;

function GetCurrentProcess: THandle;
  external 'GetCurrentProcess@kernel32.dll stdcall';
function OpenProcessToken(Process: THandle; Access: DWORD; var Token: THandle): BOOL;
  external 'OpenProcessToken@advapi32.dll stdcall';
function GetTokenInformation(Token: THandle; InfoClass: Integer; var Info: Integer;
  Length: DWORD; var Needed: DWORD): BOOL;
  external 'GetTokenInformation@advapi32.dll stdcall';
function CloseHandle(Handle: THandle): BOOL;
  external 'CloseHandle@kernel32.dll stdcall';

function ElevationType: Integer;
var
  Token: THandle;
  Kind: Integer;
  Needed: DWORD;
begin
  Result := 0;  // unknown: never a reason to refuse
  if OpenProcessToken(GetCurrentProcess, TOKEN_QUERY, Token) then
  begin
    if GetTokenInformation(Token, TOKEN_ELEVATION_TYPE, Kind, 4, Needed) then
      Result := Kind;
    CloseHandle(Token);
  end;
end;

function InitializeSetup: Boolean;
var
  Kind: Integer;
begin
  Kind := ElevationType;
  Log(Format('Elevation type of this process: %d (2 is "Run as administrator")', [Kind]));
  // /PRETENDRUNASADMIN=1 is for the build's own check that the refusal installs nothing.
  Result := (Kind <> ELEVATION_FULL) and (ExpandConstant('{param:PRETENDRUNASADMIN|0}') <> '1');
  if not Result then
  begin
    Log('Refusing to install as administrator.');
    SuppressibleMsgBox(
      'Stealth doesn''t need administrator rights, and shouldn''t be installed with them: ' +
      'Windows would then ask for an administrator whenever you remove it.' + #13#10 + #13#10 +
      'Close this, then double-click the installer to open it. ' +
      'Don''t choose "Run as administrator".' + #13#10 + #13#10 +
      'If Stealth opened this to update itself, Stealth is running as administrator: ' +
      'quit Stealth from its icon by the clock, open it again from the Start menu, ' +
      'and choose Install now again.',
      mbError, MB_OK, IDOK);
  end;
end;

// Stealth lives in the tray with no window, which Windows' own "close applications" step can't
// close. An upgrade over a running copy would then fail, so ask it to quit first. Older copies
// without --quit reject the argument and exit straight away, which is harmless.
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\Stealth.exe')) then
    Exec(ExpandConstant('{app}\Stealth.exe'), '--quit', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

