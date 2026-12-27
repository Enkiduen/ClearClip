using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

class Launcher
{
    [STAThread]
    static void Main()
    {
        try
        {
            string baseDir = AppDomain.CurrentDomain.BaseDirectory;
            string pythonw = Path.Combine(baseDir, "runtime", "pythonw.exe");
            string script = Path.Combine(baseDir, "app", "launcher.pyw");

            if (!File.Exists(pythonw) || !File.Exists(script))
            {
                MessageBox.Show(
                    "请先将整个压缩包完全解压到一个文件夹中，再双击运行「无水印高清原片助手.exe」！",
                    "无水印高清原片助手 - 提示",
                    MessageBoxButtons.OK,
                    MessageBoxIcon.Information
                );
                return;
            }

            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = pythonw;
            psi.Arguments = "\"" + script + "\"";
            psi.WorkingDirectory = Path.Combine(baseDir, "app");
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            Process.Start(psi);
        }
        catch (Exception ex)
        {
            MessageBox.Show(
                "启动失败：" + ex.Message,
                "无水印高清原片助手 - 错误",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
        }
    }
}
