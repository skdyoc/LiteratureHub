; LiteratureHub - Windows installer (Inno Setup 6, https://jrsoftware.org/isdl.php)
;
; Normally built by packaging\build.bat, which passes the version and expects
; the app in ..\dist\LiteratureHub\ (made by LiteratureHub.spec). By hand:
;
;     "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" /DMyAppVersion=<version> packaging\installer.iss
;
; Per-user install, no administrator prompt, into
;     %LOCALAPPDATA%\Programs\LiteratureHub
; Installation files and user libraries have separate roots.

#ifndef MyAppVersion
  #error Supply MyAppVersion from packaging/VERSION
#endif
#if GetFileVersion(SourcePath + "\..\dist\LiteratureHub\lithub.exe") != MyAppVersion + ".0"
  #error Console executable version mismatch. Rebuild the bundle first.
#endif
#if GetFileVersion(SourcePath + "\..\dist\LiteratureHub\LiteratureHub.exe") != MyAppVersion + ".0"
  #error Desktop executable version mismatch. Rebuild the bundle first.
#endif
#define MyAppName "LiteratureHub"
#define MyAppExeName "LiteratureHub.exe"

[Setup]
#ifdef IsolatedTest
AppId={{A42C4084-8669-4560-9BFF-A39D79A4AE17}
CreateUninstallRegKey=no
UsePreviousAppDir=no
CreateAppDir=yes
#else
AppId={{B7E4D1A2-3C5F-4E6B-9A8D-1F0E2C3B4A59}
#endif
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher=LiteratureHub contributors
AppComments=Local literature manager
LicenseFile=..\LICENSE
VersionInfoVersion={#MyAppVersion}.0
#ifdef IsolatedTest
DefaultDirName={tmp}\LiteratureHub-test
#else
DefaultDirName={localappdata}\Programs\{#MyAppName}
#endif
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
AllowNoIcons=yes
; no administrator rights needed, and none asked for: an all-users install
; would land in Program Files, where the app cannot keep its data folder
PrivilegesRequired=lowest
OutputDir=..\dist
#ifdef IsolatedTest
OutputBaseFilename=LiteratureHub-Isolated-{#MyAppVersion}
#else
OutputBaseFilename=LiteratureHub-Setup-{#MyAppVersion}
#endif
SetupIconFile=literaturehub.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; the bundled Python is 64-bit
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
; the Start Menu entry is always created; a desktop icon is the user's call
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[InstallDelete]
; the previous build's bundle may contain modules this one no longer has
Type: filesandordirs; Name: "{app}\_internal"; Check: UpgradingLiteratureHub

[Files]
Source: "installed.flag"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\LiteratureHub\LiteratureHub.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\LiteratureHub\lithub.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\dist\LiteratureHub\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion

#ifndef IsolatedTest
[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent

#endif

; [UninstallDelete] is deliberately absent. User data is kept on uninstall.

[Code]
function UpgradingLiteratureHub(): Boolean;
begin
  Result := FileExists(ExpandConstant('{app}\LiteratureHub.exe')) and
            FileExists(ExpandConstant('{app}\unins000.exe'));
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if DirExists(ExpandConstant('{app}\_internal')) and not UpgradingLiteratureHub() then
    Result := 'The selected folder contains another application. Choose an empty folder.';
end;
