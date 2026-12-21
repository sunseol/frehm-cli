//! Terminal-only prompts. Read text as data, never as a shell command.
use super::{start, CliErr, CliResult};
use std::io::{self, IsTerminal, Write};
use std::path::PathBuf;

pub(super) fn available() -> bool {
    io::stdin().is_terminal() && io::stdout().is_terminal()
}

fn local_file(line: &str) -> Option<PathBuf> {
    let raw = line.trim();
    // Try the literal path first, including literal quotes and backslashes.
    let path = PathBuf::from(raw);
    if path.is_file() {
        return path.canonicalize().ok();
    }
    let name = if let Some(name) = raw.strip_prefix('\'').and_then(|s| s.strip_suffix('\'')) {
        name.replace("'\\''", "'")
    } else if let Some(name) = raw.strip_prefix('"').and_then(|s| s.strip_suffix('"')) {
        name.to_owned()
    } else {
        raw.to_owned()
    };
    let mut chars = name.chars();
    let mut decoded = String::new();
    while let Some(c) = chars.next() {
        decoded.push(if c == '\\' { chars.next()? } else { c });
    }
    let path = if let Some(rest) = decoded.strip_prefix("~/") {
        PathBuf::from(std::env::var_os("HOME")?).join(rest)
    } else {
        PathBuf::from(decoded)
    };
    path.canonicalize().ok().filter(|p| p.is_file())
}

fn ask(prompt: &str) -> CliResult<String> {
    let mut line = String::new();
    print!("{prompt} ");
    io::stdout()
        .flush()
        .and_then(|_| io::stdin().read_line(&mut line))
        .map_err(|e| CliErr::Usage(e.to_string()))?;
    Ok(line.trim().to_owned())
}

pub(super) fn run() -> CliResult<()> {
    let locale = ["LC_ALL", "LC_MESSAGES", "LANG"]
        .iter()
        .find_map(|key| std::env::var(key).ok().filter(|s| !s.is_empty()))
        .unwrap_or_default();
    let ko = locale.starts_with("ko");
    let label = |korean, english| if ko { korean } else { english };
    println!(
        "{}",
        label(
            "Frehm · 원본을 그대로 두고 앞 5초를 새 영상으로 만듭니다.",
            "Frehm · Make a new video from the first 5 seconds. Your original stays unchanged.",
        )
    );
    let input = loop {
        let line = ask(label(
            "MP4 또는 MOV 파일을 여기로 끌어다 놓거나 경로를 붙여넣고 Enter를 누르세요. 빈 줄은 취소입니다.\n›",
            "Drag an MP4 or MOV here or paste its path, then press Enter. Leave blank to cancel.\n›",
        ))?;
        if line.is_empty() {
            return Ok(());
        }
        if let Some(file) = local_file(&line) {
            break file;
        }
        println!(
            "{}",
            label(
                "파일을 찾지 못했습니다. 폴더 대신 영상 파일 하나를 선택하세요.",
                "File not found. Choose one local video file, not a folder.",
            )
        );
    };
    let text = ask(label(
        "영상에 넣을 자막을 입력하세요. 자막 없이 만들려면 Enter를 누르세요.\n›",
        "Type a caption or press Enter to skip it.\n›",
    ))?;
    println!("{}", label("편집 중…", "Editing…"));
    let (_, output) = start::edit(&input, None, 0.0, 5.0, (!text.is_empty()).then_some(text))?;
    println!(
        "{}\n{}",
        label("완성된 영상을 열어보세요.", "Open your finished video."),
        output.display()
    );
    Ok(())
}
