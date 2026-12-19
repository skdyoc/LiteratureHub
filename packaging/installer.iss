; LiteratureHub - Windows installer (Inno Setup 6, https://jrsoftware.org/isdl.php)
;
; Normally built by packaging\build.bat, which passes the version and expects
; the app in ..\dist\LiteratureHub\ (made by LiteratureHub.spec). By hand:
;
;     "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" /DMyAppVersion=1.1.0 packaging\installer.iss
;
; Per-user install, no administrator prompt, into
;     %LOCALAPPDATA%\Programs\LiteratureHub
; The app keeps config\, data\ and secrets\ next to its exe, so the install
; folder IS the library. The uninstaller removes only the program files it
; installed and leaves that data alone.

#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif
#define MyAppName "LiteratureHub"
#define MyAppExeName "LiteratureHub.exe"

[Setup]
AppId={{B7E4D1A2-3C5F-4E6B-9A8D-1F0E2C3B4A59}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher=LiteratureHub contributors
AppComments=Local literature manager
LicenseFile=..\LICENSE
VersionInfoVersion={#MyAppVersion}.0
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
; no administrator rights needed, and none asked for: an all-users install
; would land in Program Files, where the app cannot keep its data folder
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=LiteratureHub-Setup-{#MyAppVersion}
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
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\dist\LiteratureHub\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#MyAppName}}"; Flags: nowait postinstall skipifsilent

; [UninstallDelete] is deliberately absent: config\, data\ and secrets\ in
; {app} belong to the user (the library itself lives there) and are kept.
