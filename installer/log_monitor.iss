; log_monitor.iss —— log_monitor 薄外壳安装脚本（Inno Setup 6）
; 安装到 %LOCALAPPDATA%\Programs\log_monitor（用户级、程序目录可写，在线增量更新才能逐文件替换）。
; 卸载时仅停止 {app} 目录下的本程序进程，按用户选择保留或删除运行数据（output/、.update_state/ 等）。
; 版本由 build_installer.py 通过 /DAppVersion 注入，不写版本字面量。

#ifndef AppVersion
  #error 缺少 /DAppVersion=x.y.z.w
#endif
#ifndef StagePayloadDir
  #error 缺少 /DStagePayloadDir=<解压后的载荷根目录>
#endif
#ifndef OutputDir
  #define OutputDir "..\..\temp_work\_installer_out"
#endif

#define AppDisplayName "设备监控系统"
#define AppPublisher "Huidu"

[Setup]
AppName=log_monitor
AppVersion={#AppVersion}
UninstallDisplayName={#AppDisplayName}
AppPublisher={#AppPublisher}
AppComments=log_monitor 日志监控工具
VersionInfoVersion={#AppVersion}
VersionInfoCompany={#AppPublisher}
VersionInfoDescription={#AppDisplayName}
VersionInfoProductName=log_monitor
VersionInfoProductVersion={#AppVersion}
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\log_monitor
DefaultGroupName=log_monitor
DisableProgramGroupPage=yes
OutputDir={#OutputDir}
OutputBaseFilename=log_monitor-{#AppVersion}-setup
Compression=lzma2/max
SolidCompression=yes
UninstallDisplayIcon={app}\log_monitor.exe
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: checkedonce

[Files]
Source: "{#StagePayloadDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\启动设备监控系统"; Filename: "{app}\log_monitor.exe"; WorkingDir: "{app}"
Name: "{group}\卸载 {#AppDisplayName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\设备监控系统"; Filename: "{app}\log_monitor.exe"; WorkingDir: "{app}"; Tasks: desktopicon

[Languages]
Name: "chinesesimplified"; MessagesFile: "languages\ChineseSimplified.isl"

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\log_monitor_is1"; ValueType: string; ValueName: "DisplayName"; ValueData: "{#AppDisplayName}"; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\log_monitor_is1"; ValueType: string; ValueName: "DisplayVersion"; ValueData: "{#AppVersion}"
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\log_monitor_is1"; ValueType: string; ValueName: "DisplayIcon"; ValueData: "{app}\log_monitor.exe,0"
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\log_monitor_is1"; ValueType: string; ValueName: "UninstallString"; ValueData: """{uninstallexe}"" /SUPPRESSMSGBOXES"
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\log_monitor_is1"; ValueType: string; ValueName: "Publisher"; ValueData: "{#AppPublisher}"
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\log_monitor_is1"; ValueType: string; ValueName: "InstallLocation"; ValueData: "{app}"
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\log_monitor_is1"; ValueType: dword; ValueName: "NoModify"; ValueData: "1"
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Uninstall\log_monitor_is1"; ValueType: dword; ValueName: "NoRepair"; ValueData: "1"

[Run]
Filename: "{app}\log_monitor.exe"; Description: "立即启动 {#AppDisplayName}"; WorkingDir: "{app}"; Flags: postinstall nowait skipifsilent unchecked

[Code]
// 仅停止 {app} 下的 log_monitor.exe（按可执行文件路径归属），绝不按进程名模糊杀其他进程。
var
  KeepUserData: Boolean;
  Dummy: Integer;

function HasSwitch(Switch: string): Boolean;
begin
  Result := Pos(UpperCase(Switch), UpperCase(GetCmdTail)) > 0;
end;

function InitializeUninstall(): Boolean;
var
  AppDir: string;
  PsPath: string;
  ScriptPath: string;
  Lines: TStringList;
begin
  Result := True;
  KeepUserData := not HasSwitch('/DELETEDATA=1');
  AppDir := ExpandConstant('{app}');
  PsPath := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe');
  ScriptPath := ExpandConstant('{tmp}\stop_log_monitor.ps1');
  Lines := TStringList.Create;
  try
    Lines.Add('param([string]$AppDir)');
    Lines.Add('Get-CimInstance Win32_Process -Filter "Name = ''log_monitor.exe''" |');
    Lines.Add('  Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($AppDir, [StringComparison]::OrdinalIgnoreCase) } |');
    Lines.Add('  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }');
    Lines.SaveToFile(ScriptPath);
    Exec(PsPath, '-NoProfile -ExecutionPolicy Bypass -File "' + ScriptPath + '" "' + AppDir + '"',
         '', SW_HIDE, ewWaitUntilTerminated, Dummy);
  finally
    Lines.Free;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  AppDir: string;
begin
  if (CurUninstallStep = usUninstall) and (not HasSwitch('/DELETEDATA=1')) and (not HasSwitch('/KEEPDATA=1')) then
  begin
    if MsgBox('是否同时删除运行数据（output、截图、日志与更新缓存）？' + #13#10 +
              '选择「否」仅卸载程序，保留现场数据。', mbConfirmation, MB_YESNO) = IDYES then
      KeepUserData := False;
  end;
  if CurUninstallStep = usPostUninstall then
  begin
    AppDir := ExpandConstant('{app}');
    if not KeepUserData then
    begin
      DelTree(AppDir + '\output', True, True, True);
      DelTree(AppDir + '\screenshot', True, True, True);
      DelTree(AppDir + '\switch_log', True, True, True);
      DelTree(AppDir + '\.update_state', True, True, True);
      DeleteFile(AppDir + '\device_monitoring_data.json');
      DeleteFile(AppDir + '\device_error.txt');
      DeleteFile(AppDir + '\device_info_cache.json');
      DeleteFile(AppDir + '\task_checkpoint.json');
    end;
  end;
end;
