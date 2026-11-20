using System.IO;
using System.IO.Pipes;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.Json;

namespace SmmDesktop;

sealed class PipeHost : IDisposable
{
    readonly NamedPipeServerStream _pipe;
    readonly BinaryReader _reader;
    readonly BinaryWriter _writer;
    readonly object _writeLock = new();
    public string Name { get; }

    public PipeHost(string name)
    {
        Name = name;
        var security = new PipeSecurity();
        security.AddAccessRule(new PipeAccessRule(
            WindowsIdentity.GetCurrent().User!,
            PipeAccessRights.FullControl,
            AccessControlType.Allow));
        _pipe = NamedPipeServerStreamAcl.Create(
            name, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous,
            65536, 65536, security);
        _reader = new BinaryReader(_pipe, Encoding.UTF8, leaveOpen: true);
        _writer = new BinaryWriter(_pipe, Encoding.UTF8, leaveOpen: true);
    }

    public Task WaitForConnectionAsync(CancellationToken token = default) => _pipe.WaitForConnectionAsync(token);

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
        _writer.Dispose();
        _pipe.Dispose();
    }
}
