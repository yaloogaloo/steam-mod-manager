using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.Json;
using Microsoft.Win32.SafeHandles;

namespace SmmDesktop;

sealed class PipeHost : IDisposable
{
    readonly NamedPipeServerStream _pipe;
    readonly BinaryReader _reader;
    readonly BinaryWriter _writer;
    readonly object _writeLock = new();
    public string Name { get; }
    public bool HasAppContainerGrant { get; }

    const int TokenAppContainerSid = 31;
    const int InsufficientBuffer = 122;
    [DllImport("advapi32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    static extern bool GetTokenInformation(SafeAccessTokenHandle token, int informationClass,
        IntPtr information, int length, out int required);

    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    static extern bool GetNamedPipeClientSessionId(SafePipeHandle pipe, out uint sessionId);

    static SecurityIdentifier? AppContainerSid(WindowsIdentity identity)
    {
        var token = identity.AccessToken;
        if (GetTokenInformation(token, TokenAppContainerSid, IntPtr.Zero, 0, out var size)
            || Marshal.GetLastWin32Error() != InsufficientBuffer || size < IntPtr.Size)
            throw new Win32Exception(Marshal.GetLastWin32Error());
        var buffer = Marshal.AllocHGlobal(size);
        try
        {
            if (!GetTokenInformation(token, TokenAppContainerSid, buffer, size, out _))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            var sid = Marshal.ReadIntPtr(buffer);
            return sid == IntPtr.Zero ? null : new SecurityIdentifier(sid);
        }
        finally { Marshal.FreeHGlobal(buffer); }
    }

    public PipeHost(string name)
    {
        Name = name;
        var security = new PipeSecurity();
        using var identity = WindowsIdentity.GetCurrent(TokenAccessLevels.Query);
        security.AddAccessRule(new PipeAccessRule(
            identity.User!,
            PipeAccessRights.FullControl,
            AccessControlType.Allow));
        // An AppContainer must pass both the user and package access checks.
        // Grant only this process's package SID. Exclude CreateNewInstance
        // (which overlaps generic write), Delete, ChangePermissions and TakeOwnership.
        var package = AppContainerSid(identity);
        if (package is not null)
        {
            security.AddAccessRule(new PipeAccessRule(package,
                PipeAccessRights.ReadData | PipeAccessRights.WriteData | PipeAccessRights.ReadAttributes
                | PipeAccessRights.WriteAttributes | PipeAccessRights.ReadExtendedAttributes
                | PipeAccessRights.WriteExtendedAttributes | PipeAccessRights.ReadPermissions | PipeAccessRights.Synchronize,
                AccessControlType.Allow));
            HasAppContainerGrant = true;
        }
        _pipe = NamedPipeServerStreamAcl.Create(
            name, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous,
            65536, 65536, security);
        _reader = new BinaryReader(_pipe, Encoding.UTF8, leaveOpen: true);
        _writer = new BinaryWriter(_pipe, Encoding.UTF8, leaveOpen: true);
    }

    public async Task WaitForConnectionAsync(CancellationToken token = default)
    {
        await _pipe.WaitForConnectionAsync(token);
        if (!GetNamedPipeClientSessionId(_pipe.SafePipeHandle, out var sessionId))
            throw new Win32Exception(Marshal.GetLastWin32Error());
        using var process = Process.GetCurrentProcess();
        if (sessionId != process.SessionId)
            throw new UnauthorizedAccessException("IPC client belongs to another Windows session.");
    }

    public Dictionary<string, JsonElement>? ReadMessage()
    {
        try
        {
            var size = _reader.ReadInt32();
            if (size <= 0 || size > 8 * 1024 * 1024)
                return null;
            var body = _reader.ReadBytes(size);
            return JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(body);
        }
        catch (EndOfStreamException)
        {
            return null;
        }
        catch (IOException)
        {
            return null;
        }
    }

    public void WriteMessage(object message) => WriteRaw(JsonSerializer.SerializeToUtf8Bytes(message));

    public void WriteRaw(byte[] body)
    {
        lock (_writeLock)
        {
            _writer.Write(body.Length);
            _writer.Write(body);
            _writer.Flush();
        }
    }

    public void Dispose()
    {
        _reader.Dispose();
        try
        {
            if (_pipe.IsConnected)
                _writer.Dispose();
        }
        finally { _pipe.Dispose(); }
    }
}
