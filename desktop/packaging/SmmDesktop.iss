#define MyAppName "SMM 候选版 (WebView2)"
#define MyAppVersion "0.3.1"
#define MyAppPublisher "Steam Mod Manager"
#define MyAppExeName "SmmDesktop.exe"

#ifndef PayloadDir
#error Pass /DPayloadDir=...
#endif
#ifndef OutputDir
#error Pass /DOutputDir=...
#endif

[Setup]
AppId={{8E3C6A11-9C2F-4B7A-A1D4-0F6B2E9C7A31}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\SMM-WebView2-Candidate
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir={#OutputDir}
OutputBaseFilename=SMM-WebView2-Candidate-Setup
SetupIconFile=..\..\resources\app.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#MyAppExeName}
UninstallDisplayName={#MyAppName}
CloseApplications=yes
RestartApplications=no
UsePreviousAppDir=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; Candidate must not replace the official Qt SMM install or its Start Menu name.
DisableWelcomePage=no
InfoBeforeFile=INFOBEFORE.txt

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加图标:"; Flags: unchecked

[Files]
Source: "{#PayloadDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "安装后启动候选版（只读预览）"; Flags: nowait postinstall skipifsilent

[Code]
function WebView2Installed: Boolean;
var
  Version: String;
begin
  Result :=
    RegQueryStringValue(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', Version)
    or RegQueryStringValue(HKCU, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}', 'pv', Version);
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  if (not WebView2Installed) and (not WizardSilent) then
    MsgBox('未检测到 Microsoft Edge WebView2 Runtime。安装完成后首次启动可能失败。请先安装 WebView2 运行时，不要把该运行时捆绑进未授权的第三方压缩工具。', mbInformation, MB_OK);
end;
