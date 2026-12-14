using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

internal static class Launcher
{
    [StructLayout(LayoutKind.Sequential)]
    private struct StartupInfo
    {
        public int Size;
        public IntPtr Reserved, Desktop, Title;
        public int X, Y, XSize, YSize, XCountChars, YCountChars, FillAttribute, Flags;
        public short ShowWindow, ReservedSize;
        public IntPtr ReservedData, Input, Output, Error;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ProcessInfo
    {
        public IntPtr Process, Thread;
        public int ProcessId, ThreadId;
    }

    [DllImport("kernel32.dll")]
    private static extern IntPtr GetCurrentProcess();

    [DllImport("kernel32.dll")]
    private static extern IntPtr GetStdHandle(int handle);

    [DllImport("kernel32.dll")]
    private static extern bool DuplicateHandle(IntPtr sourceProcess, IntPtr source,
        IntPtr targetProcess, out IntPtr target, int access, bool inherit, int options);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
    private static extern bool CreateProcess(string executable, StringBuilder commandLine,
        IntPtr processAttributes, IntPtr threadAttributes, bool inheritHandles, uint flags,
        IntPtr environment, string directory, ref StartupInfo startup, out ProcessInfo process);

    [DllImport("kernel32.dll")]
    private static extern uint WaitForSingleObject(IntPtr handle, uint milliseconds);

    [DllImport("kernel32.dll")]
    private static extern bool GetExitCodeProcess(IntPtr handle, out int code);

    [DllImport("kernel32.dll")]
    private static extern bool CloseHandle(IntPtr handle);

    private static IntPtr InheritableStandardHandle(int number)
    {
        IntPtr process = GetCurrentProcess();
        IntPtr copy;
        return DuplicateHandle(process, GetStdHandle(number), process, out copy, 0, true, 2)
            ? copy : IntPtr.Zero;
    }

    private static int Main()
    {
        string native = AppDomain.CurrentDomain.BaseDirectory;
        string project = Path.GetFullPath(Path.Combine(native, ".."));
        string python = Path.Combine(project, @".venv\Scripts\python.exe");
        var command = new StringBuilder("\"" + python + "\" -I -B \"" + Path.Combine(native, "host.py") + "\"");
        var startup = new StartupInfo
        {
            Size = Marshal.SizeOf(typeof(StartupInfo)),
            Flags = 0x100, // STARTF_USESTDHANDLES
            Input = InheritableStandardHandle(-10),
            Output = InheritableStandardHandle(-11),
            Error = InheritableStandardHandle(-12)
        };
        ProcessInfo child;
        try
        {
            const uint CreateNoWindow = 0x08000000;
            if (startup.Input == IntPtr.Zero || startup.Output == IntPtr.Zero ||
                !CreateProcess(python, command, IntPtr.Zero, IntPtr.Zero, true, CreateNoWindow,
                               IntPtr.Zero, project, ref startup, out child))
            {
                Console.Error.WriteLine("Could not launch VCP Gemini Bridge native host.");
                return 1;
            }
        }
        finally
        {
            if (startup.Input != IntPtr.Zero) CloseHandle(startup.Input);
            if (startup.Output != IntPtr.Zero) CloseHandle(startup.Output);
            if (startup.Error != IntPtr.Zero) CloseHandle(startup.Error);
        }
        CloseHandle(child.Thread);
        try
        {
            int exitCode;
            return WaitForSingleObject(child.Process, uint.MaxValue) == 0 &&
                GetExitCodeProcess(child.Process, out exitCode) ? exitCode : 1;
        }
        finally
        {
            CloseHandle(child.Process);
        }
    }
}
