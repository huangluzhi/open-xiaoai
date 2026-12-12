# The password box returns a SecureString. On Windows, ConvertFrom-SecureString
# without an explicit key uses DPAPI under the current Windows user.
$ErrorActionPreference = 'Stop'
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    throw 'Windows DPAPI is required.'
}
Add-Type -AssemblyName PresentationFramework
$window = New-Object System.Windows.Window
$window.Title = 'LX06 · Gemini Live'
$window.Width = 490
$window.Height = 320
$window.ResizeMode = 'NoResize'
$window.WindowStartupLocation = 'CenterScreen'
$window.Topmost = $true
$panel = New-Object System.Windows.Controls.StackPanel
$panel.Margin = '24'
$window.Content = $panel
$instructions = New-Object System.Windows.Controls.TextBlock
$instructions.Text = "在本机配置 Gemini API 密钥`n`n密钥由 Windows 当前账户加密保存在项目的 .local 目录。仅本机服务用于连接 Google，不会发送到音箱或聊天。请使用专用密钥，并在 Google 控制台设置用量限制。"
$instructions.TextWrapping = 'Wrap'
$instructions.FontSize = 14
$instructions.LineHeight = 21
[void]$panel.Children.Add($instructions)
$entry = New-Object System.Windows.Controls.PasswordBox
$entry.Margin = '0,16,0,12'
$entry.Padding = '8'
$entry.MaxLength = 512
[void]$panel.Children.Add($entry)
$buttons = New-Object System.Windows.Controls.StackPanel
$buttons.Orientation = 'Horizontal'
$buttons.HorizontalAlignment = 'Right'
[void]$panel.Children.Add($buttons)
$dismiss = New-Object System.Windows.Controls.Button
$dismiss.Content = '暂不配置'
$dismiss.Padding = '15,6'
$dismiss.IsCancel = $true
[void]$buttons.Children.Add($dismiss)
$save = New-Object System.Windows.Controls.Button
$save.Content = '加密保存'
$save.Margin = '10,0,0,0'
$save.Padding = '15,6'
$save.IsDefault = $true
$save.IsEnabled = $false
[void]$buttons.Children.Add($save)
$entry.Add_PasswordChanged({ $save.IsEnabled = $entry.SecurePassword.Length -ge 16 })
$save.Add_Click({ $window.DialogResult = $true })
$window.Add_ContentRendered({ [void]$entry.Focus() })
if ($window.ShowDialog()) {
    $privateDirectory = Join-Path $PSScriptRoot '.local'
    [void][IO.Directory]::CreateDirectory($privateDirectory)
    $secret = $entry.SecurePassword
    try {
        $protected = ConvertFrom-SecureString -SecureString $secret
        [IO.File]::WriteAllText((Join-Path $privateDirectory 'gemini.dpapi'), $protected)
        Write-Output 'Key saved with Windows DPAPI.'
    } finally {
        $secret.Dispose()
        $entry.Clear()
    }
} else {
    Write-Output 'No changes to Gemini credentials.'
}
