use std::{env, fs, path::PathBuf};

fn main() {
    // The pinned upstream serializer needs only the constants from its public C header.
    // Derive those directly to keep the Arena build independent of bindgen/libclang.
    const HEADER: &str = "upstream/RoboCupGameControlData.h";
    println!("cargo:rerun-if-changed={HEADER}");
    let mut bindings = String::from(
        "pub const GAMECONTROLLER_STRUCT_SIZE: usize = 18 + 2 * (10 + 3 * MAX_NUM_PLAYERS as usize);\n\
         pub const GAMECONTROLLER_RETURN_STRUCT_SIZE: usize = 8 + 6 * 4;\n",
    );
    for line in include_str!("upstream/RoboCupGameControlData.h").lines() {
        let Some(definition) = line.strip_prefix("#define ") else {
            continue;
        };
        let mut parts = definition.split_ascii_whitespace();
        let name = parts.next().unwrap();
        let Some(value) = parts.next() else { continue };
        if matches!(
            name,
            "GAMECONTROLLER_STRUCT_HEADER" | "GAMECONTROLLER_RETURN_STRUCT_HEADER"
        ) {
            bindings.push_str(&format!("pub const {name}: &[u8] = b{value};\n"));
        } else if matches!(
            name,
            "GAMECONTROLLER_DATA_PORT" | "GAMECONTROLLER_RETURN_PORT"
        ) {
            let value: u16 = value.parse().expect("invalid GameController data port");
            bindings.push_str(&format!("pub const {name}: u16 = {value};\n"));
        } else if let Ok(value) = value.parse::<u8>() {
            bindings.push_str(&format!("pub const {name}: u8 = {value};\n"));
        }
    }
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    fs::write(out.join("bindings.rs"), bindings).unwrap();
}
