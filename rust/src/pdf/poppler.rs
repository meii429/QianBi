//! On Unix desktops without a system PDF framework, use the Poppler tools.

use std::{path::Path, process::Command};

use anyhow::{Context, Result, ensure};
use image::RgbaImage;

fn info(path: &Path, page: u32) -> Result<String> {
    let output = Command::new("pdfinfo")
        .env("LC_ALL", "C")
        .args(["-box", "-f", &page.to_string(), "-l", &page.to_string()])
        .arg(std::path::absolute(path)?)
        .output()
        .context("读取 PDF 需要安装 poppler-utils（pdfinfo）")?;
    ensure!(
        output.status.success(),
        "无法打开 PDF，请检查文件、密码或页码"
    );
    Ok(String::from_utf8_lossy(&output.stdout).into_owned())
}

pub(crate) fn page_count(path: &Path) -> Result<u32> {
    info(path, 1)?
        .lines()
        .find_map(|line| line.strip_prefix("Pages:")?.trim().parse().ok())
        .context("无法读取 PDF 页数")
}

pub(crate) fn render(path: &Path, page: u32) -> Result<RgbaImage> {
    let details = info(path, page)?;
    let size = details
        .lines()
        .find_map(|line| line.split_once("size:")?.1.split_once(" x "))
        .context("无法读取 PDF 页面尺寸")?;
    let width = size.0.trim().parse()?;
    let height = size
        .1
        .split_whitespace()
        .next()
        .context("无法读取 PDF 高度")?
        .parse()?;
    let rotation: i32 = details
        .lines()
        .find_map(|line| line.split_once("rot:")?.1.trim().parse().ok())
        .unwrap_or_default();
    let (w, h) = super::raster_size(width, height)?;
    let output = Command::new("pdftoppm")
        .args([
            "-singlefile",
            "-png",
            "-cropbox",
            "-f",
            &page.to_string(),
            "-l",
            &page.to_string(),
        ])
        .args(["-scale-to-x", &w.to_string(), "-scale-to-y", &h.to_string()])
        .arg(std::path::absolute(path)?)
        .output()
        .context("渲染 PDF 需要安装 poppler-utils（pdftoppm）")?;
    ensure!(output.status.success(), "无法渲染 PDF 页面");
    let image = image::load_from_memory(&output.stdout)?.into_rgba8();
    let expected = if rotation.rem_euclid(180) == 90 {
        (h, w)
    } else {
        (w, h)
    };
    ensure!(image.dimensions() == expected, "PDF 页面尺寸异常");
    Ok(image)
}
