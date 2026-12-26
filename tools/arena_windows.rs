//! Native console entry for the relocatable Windows distribution.
use std::{env, io, process::{self, Command}};

fn launch() -> io::Result<i32> {
    let exe = env::current_exe()?;
    let root = exe.parent().unwrap();
    let runtime = root.join("runtime");
    let mut command = Command::new(runtime.join("python.exe"));
    command.env("EFC_ARENA_OPENSSL", root.join("openssl/openssl.exe"))
           .env("NoDefaultCurrentDirectoryInExePath", "1")
           .env("EFC_ARENA_GC_BINARY", root.join("gc/arena-gc.exe"))
           .args(["-I", "-B", "-X", "utf8"]);
    let mut args = env::args_os().skip(1).peekable();
    if matches!(args.peek().and_then(|s| s.to_str()), Some("run" | "match")) {
        command.env("EFC_ARENA_WINDOWS_PARENT", process::id().to_string());
    }
    match args.peek().and_then(|s| s.to_str()) {
        Some("match" | "seat_identity" | "export_replay") => {
            let script = args.next().unwrap();
            command.arg(root.join("launcher").join(script).with_extension("py"));
        }
        _ => {
            command.arg(root.join("launcher/arena-server"));
            if args.peek().is_none() { command.arg("launcher"); }
        }
    }
    Ok(command.args(args).status()?.code().unwrap_or(1))
}

fn main() {
    let code = launch().unwrap_or_else(|e| { eprintln!("Cannot start Arena: {e}"); 1 });
    if code != 0 && env::args_os().len() == 1 {
        eprintln!("Press Enter to close.");
        let _ = io::stdin().read_line(&mut String::new());
    }
    process::exit(code);
}
