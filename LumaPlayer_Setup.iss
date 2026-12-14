[Setup]
AppName=Luma Player
AppVersion=2.1.0
AppPublisher=Hansaka Nethmina
AppPublisherURL=https://github.com/hansaka11/luma-video-player
DefaultDirName={autopf}\Luma Player
DefaultGroupName=Luma Player
AllowNoIcons=yes
OutputDir=Output
OutputBaseFilename=LumaPlayer_Setup_v2.1.0
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\LumaPlayer.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ChangesAssociations=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "dist\LumaPlayer\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "vc_redist.x64.exe"; DestDir: "{tmp}"; Flags: deleteafterinstall

[Registry]
Root: HKCU; Subkey: "Software\Classes\Applications\LumaPlayer.exe\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\LumaPlayer.exe"" ""%1"""; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\Applications\LumaPlayer.exe\SupportedTypes"; ValueType: string; ValueName: ".mp4"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\Applications\LumaPlayer.exe\SupportedTypes"; ValueType: string; ValueName: ".mkv"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\Applications\LumaPlayer.exe\SupportedTypes"; ValueType: string; ValueName: ".avi"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\Applications\LumaPlayer.exe\SupportedTypes"; ValueType: string; ValueName: ".mov"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\Applications\LumaPlayer.exe\SupportedTypes"; ValueType: string; ValueName: ".webm"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\Applications\LumaPlayer.exe\SupportedTypes"; ValueType: string; ValueName: ".mp3"; ValueData: ""
Root: HKCU; Subkey: "Software\Classes\Applications\LumaPlayer.exe\SupportedTypes"; ValueType: string; ValueName: ".flac"; ValueData: ""

[Icons]
Name: "{group}\Luma Player"; Filename: "{app}\LumaPlayer.exe"
Name: "{autodesktop}\Luma Player"; Filename: "{app}\LumaPlayer.exe"; Tasks: desktopicon

[Run]
Filename: "{tmp}\vc_redist.x64.exe"; Parameters: "/install /quiet /norestart"; StatusMsg: "Installing required system components..."; Flags: waituntilterminated
Filename: "{app}\LumaPlayer.exe"; Description: "{cm:LaunchProgram,Luma Player}"; Flags: nowait postinstall skipifsilent