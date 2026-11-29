; Stream Deck CYD - Inno Setup script. Built by installer/build.py, which passes
; AppVersion, AppDir (PyInstaller output), IconFile and OutDir.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6B7C2E4A-9D3F-4C1B-8E5A-2F7D1C9B3A60}
AppName=Stream Deck CYD
AppVersion={#AppVersion}
AppVerName=Stream Deck CYD {#AppVersion}
AppPublisher=Sare93
AppPublisherURL=https://github.com/Sare93/streamdeck
AppSupportURL=https://github.com/Sare93/streamdeck
; Per-user install: no administrator prompt
PrivilegesRequired=lowest
DefaultDirName={autopf}\Stream Deck CYD
DefaultGroupName=Stream Deck CYD
DisableProgramGroupPage=yes
OutputDir={#OutDir}
OutputBaseFilename=StreamDeckCYD-Setup-{#AppVersion}
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\StreamDeckCYD.exe
UninstallDisplayName=Stream Deck CYD
WizardStyle=modern
Compression=lzma2/ultra64
SolidCompression=yes
CloseApplications=yes
RestartApplications=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "brazilianportuguese"; MessagesFile: "compiler:Languages\BrazilianPortuguese.isl"

[CustomMessages]
english.StartWithWindows=Start Stream Deck CYD with Windows (in the tray)
brazilianportuguese.StartWithWindows=Iniciar o Stream Deck CYD com o Windows (na bandeja)
english.LaunchNow=Open Stream Deck CYD
brazilianportuguese.LaunchNow=Abrir o Stream Deck CYD

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "startup"; Description: "{cm:StartWithWindows}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "{#AppDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Stream Deck CYD"; Filename: "{app}\StreamDeckCYD.exe"
Name: "{autodesktop}\Stream Deck CYD"; Filename: "{app}\StreamDeckCYD.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; \
  ValueName: "StreamDeckCYD"; ValueData: """{app}\StreamDeckCYD.exe"" --minimized"; \
  Flags: uninsdeletevalue; Tasks: startup

[Run]
Filename: "{app}\StreamDeckCYD.exe"; Description: "{cm:LaunchNow}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM StreamDeckCYD.exe"; Flags: runhidden; RunOnceId: "KillApp"
