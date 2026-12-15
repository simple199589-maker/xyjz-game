#ifndef Version
  #error Version is required
#endif
#ifndef Inputs
  #error Inputs is required
#endif
#define BinaryDir "{app}\versions\" + Version

[Setup]
AppId={{14C11993-B2C6-4297-86D3-D1661ED42A71}
AppName=XYJZ Helper
AppVersion={#Version}
VersionInfoVersion={#Version}.0
DefaultDirName={sd}\XYJZHelper
DefaultGroupName=XYJZ Helper
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableProgramGroupPage=yes
DisableDirPage=auto
UsePreviousAppDir=yes
CloseApplications=no
RestartApplications=no
UninstallDisplayIcon={#BinaryDir}\XYJZHelper.exe
Compression=lzma2
SolidCompression=yes
SetupIconFile=..\assets\xyjz_dev.ico
OutputBaseFilename=XYJZHelper-{#Version}-win-x64-setup

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "{#Inputs}\XYJZHelper\*"; DestDir: "{#BinaryDir}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\XYJZ Helper"; Filename: "{#BinaryDir}\XYJZHelper.exe"; WorkingDir: "{#BinaryDir}"; Check: not IsSmokeInstall

[Run]
Filename: "{#BinaryDir}\XYJZHelper.exe"; Description: "Start XYJZ Helper"; Flags: nowait postinstall skipifsilent
Filename: "{#BinaryDir}\XYJZHelper.exe"; Flags: nowait skipifnotsilent; Check: IsClientUpdate

[Code]
function IsClientUpdate: Boolean;
begin
  Result := ExpandConstant('{param:XYJZAUTOUPDATE|0}') = '1';
end;

function IsSmokeInstall: Boolean;
begin
  Result := ExpandConstant('{param:XYJZSMOKEINSTALL|0}') = '1';
end;
