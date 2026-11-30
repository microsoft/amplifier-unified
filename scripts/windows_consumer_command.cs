// Compiled by the native setup build owner, then embedded in that setup file.
// This stable command only enters the original private Python. The installed
// receipt owner checks its identity and selects the ordinary app generation.
using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text;
[assembly:System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]
namespace UnifiedBootstrap {
    internal static class ConsumerCommand {
        static string Quote(string value) {
            var result = new StringBuilder("\""); int slashes = 0;
            foreach(char c in value) {
                if(c=='\\') { slashes++; continue; }
                if(c=='\"') { result.Append('\\',slashes*2+1); result.Append(c); }
                else { result.Append('\\',slashes); result.Append(c); }
                slashes=0;
            }
            result.Append('\\',slashes*2); result.Append('"'); return result.ToString();
        }
        public static int Main(string[] args) {
            try {
                string executable=Path.GetFullPath(Assembly.GetExecutingAssembly().Location);
                string bin=Path.GetDirectoryName(executable), root=Path.GetDirectoryName(bin);
                if(Path.GetFileName(bin)!="bin" || Path.GetFileName(executable)!="amplifier-unified.exe")
                    throw new IOException("Open the installed Amplifier command.");
                string python=Path.Combine(root,"host","python","python.exe");
                var arguments=new[]{"-B","-I","-m","amplifier_web.windows_consumer_payload","--root",root,"--"}.Concat(args);
                var info=new ProcessStartInfo(python,String.Join(" ",arguments.Select(Quote))) {
                    UseShellExecute=false, WorkingDirectory=root
                };
                // A terminal sends cancellation to both processes. Let Python
                // finish its cleanup and report its actual status to the caller.
                Console.CancelKeyPress+=(sender,eventArgs)=>eventArgs.Cancel=true;
                using(var child=Process.Start(info)) { child.WaitForExit(); return child.ExitCode; }
            } catch(Exception error) {
                Console.Error.WriteLine("Amplifier could not start: "+error.Message); return 1;
            }
        }
    }
}
