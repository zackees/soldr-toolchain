fn main() -> std::io::Result<()> {
    let text = std::fs::read_to_string("release-fixture.txt")?;
    println!("{}", text.len() == 0);
    Ok(())
}
