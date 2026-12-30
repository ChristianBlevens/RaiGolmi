// What of this PC decides whether the machine comes back after Windows restarts, said in the log at
// every start. Nothing of RaiGolmi's runs before somebody is signed in: its window, the GPU it draws
// on and Docker Desktop all belong to a signed-in user. So it is Windows' automatic sign-in, then
// what starts at a sign-in (Settings.ApplyStartAtLogin, Docker Desktop's own setting), and the times
// here say how the last start went.
using System;
using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Security;
using Microsoft.Win32;

static class WindowsRestart
{
    public const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
    // Where Task Manager's Startup page turns a Run entry off: a value of its name whose first byte
    // is odd.
    const string ApprovedKey = @"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run";
    const string WinlogonKey = @"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon";

    public static void Say(string openedBy, Action<string> note)
    {
        try
        {
            DateTime now = DateTime.UtcNow, up = now - TimeSpan.FromMilliseconds(Environment.TickCount64);
            WTSINFOEX session = Session();
            DateTime signedIn = DateTime.FromFileTimeUtc(session.Data.LogonTime);
            note("windows: started " + Z(up) + ", signed in " + Z(signedIn) + " (" + Seconds(signedIn - up) +
                 " later), this launcher opened " + openedBy + " " + Z(now) + " (" + Seconds(now - signedIn) +
                 " after the sign-in); the session is " + (session.Data.SessionFlags == Locked ? "locked" : "not locked"));
            note("windows: automatic sign-in (AutoAdminLogon) is " + (AutoSignIn() ? "on" :
                 "not set, so after a power cut nothing starts until somebody signs in, unless the account " +
                 "has no password") + "; at sign-in, RaiGolmi: " + AtSignIn("RaiGolmi") +
                 ", Docker Desktop: " + AtSignIn("Docker Desktop"));
        }
        catch (Exception e) when (e is Win32Exception || e is SecurityException || e is IOException ||
                                  e is UnauthorizedAccessException)
        {
            note("windows: what comes back after a restart could not be read: " + e.Message);
        }
    }

    static string Z(DateTime at) { return at.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'"); }

    static string Seconds(TimeSpan span) { return Math.Round(span.TotalSeconds) + " s"; }

    static bool AutoSignIn()
    {
        using (RegistryKey key = Registry.LocalMachine.OpenSubKey(WinlogonKey))
            return key != null && Convert.ToString(key.GetValue("AutoAdminLogon")) == "1";
    }

    // The Run entry of that name, as Windows will treat it.
    static string AtSignIn(string name)
    {
        using (RegistryKey run = Registry.CurrentUser.OpenSubKey(RunKey))
        using (RegistryKey approved = Registry.CurrentUser.OpenSubKey(ApprovedKey))
        {
            object command = run == null ? null : run.GetValue(name);
            if (command == null)
                return "not started";
            var state = approved == null ? null : approved.GetValue(name) as byte[];
            return state != null && state.Length > 0 && (state[0] & 1) == 1
                ? "turned off in Task Manager's Startup page" : "started (" + command + ")";
        }
    }

    static WTSINFOEX Session()
    {
        IntPtr buffer;
        uint size;
        if (!WTSQuerySessionInformation(IntPtr.Zero, WTS_CURRENT_SESSION, WTSSessionInfoEx, out buffer, out size))
            throw new Win32Exception();
        try
        {
            return Marshal.PtrToStructure<WTSINFOEX>(buffer);
        }
        finally
        {
            WTSFreeMemory(buffer);
        }
    }

    const uint WTS_CURRENT_SESSION = 0xFFFFFFFF;
    const int WTSSessionInfoEx = 25, Locked = 0;     // WTS_SESSIONSTATE_LOCK

    // wtsapi32.h: Level, then a union whose one member is level 1's.
    [StructLayout(LayoutKind.Sequential)]
    public struct WTSINFOEX
    {
        public uint Level;
        public WTSINFOEX_LEVEL1 Data;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    public struct WTSINFOEX_LEVEL1
    {
        public uint SessionId;
        public int SessionState, SessionFlags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 33)] public string WinStationName;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 21)] public string UserName;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 18)] public string DomainName;
        public long LogonTime, ConnectTime, DisconnectTime, LastInputTime, CurrentTime;
        public uint IncomingBytes, OutgoingBytes, IncomingFrames, OutgoingFrames,
                    IncomingCompressedBytes, OutgoingCompressedBytes;
    }

    [DllImport("wtsapi32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern bool WTSQuerySessionInformation(IntPtr server, uint session, int infoClass, out IntPtr buffer, out uint size);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr buffer);
}
