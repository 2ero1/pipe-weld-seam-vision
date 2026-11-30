# 界面工程（WPF）

从 1.1.2 单文件 EXE 反编译还原的界面工程，1.1.4 起在此直接改界面并编译。

## 构成

- `MainWindow.xaml` / `App.xaml`：ILSpy + BamlDecompiler 还原的原始界面与主题资源（配色、按钮、卡片、输入框样式都在 `App.xaml`）。
- `WeldVision/MainWindow.cs`：反编译后的界面逻辑（已补 `partial`，去掉了 XAML 会生成的字段与 `InitializeComponent`）。
- `WeldVision/CameraPicker.cs`：1.1.4 新增，“选择相机”弹窗（同一套深色样式）。
- `WeldVision/EngineClient.cs`：与 Python 引擎的 stdin/stdout JSON 通信。
- `Properties/AssemblyInfo.cs`：文件版本在此（`AssemblyFileVersion`）。

## 编译

```bat
dotnet publish -c Release -r win-x64 --self-contained true ^
  -p:PublishSingleFile=true -p:IncludeNativeLibrariesForSelfExtract=true ^
  -p:EnableCompressionInSingleFile=true -o publish
```

产物 `publish\钢管焊缝检测.exe` 直接替换安装目录同名文件即可；`python\`、`engine\`、`assets\` 等外部目录不变。

## 自检开关

- `--test-layout`：布局自检
- `--test-picker`：用三台假相机打开“选择相机”弹窗，用于验收样式
- `--test-controls` / `--test-save-images` / `--test-live`：原程序自带

## 加控件的位置

“采集与保存”页在 `MainWindow.xaml` 的 `<TabItem Header="采集与保存">`，相机 IP 下方即 `EnumerateCameraButton` 与 `EnumerateStatus`。
事件处理在 `MainWindow.cs` 的 `EnumerateCameras` / `OnCameras`，后端命令为 `enum_cameras`（`engine/runtime/service.py`）。
