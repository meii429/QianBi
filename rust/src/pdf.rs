//! Rasterize one PDF page at 144 dpi, using the native document renderer.

use crate::rendering::{MAX_DIMENSION, MAX_PIXELS};
use anyhow::{Result, ensure};

#[cfg_attr(windows, path = "pdf/windows.rs")]
#[cfg_attr(target_os = "macos", path = "pdf/macos.rs")]
#[cfg_attr(not(any(windows, target_os = "macos")), path = "pdf/poppler.rs")]
mod platform;

pub(crate) use platform::{page_count, render};

fn raster_size(width: f64, height: f64) -> Result<(u32, u32)> {
    ensure!(
        width.is_finite() && height.is_finite() && width > 0.0 && height > 0.0,
        "PDF 页面尺寸无效"
    );
    let scale = 2.0_f64
        .min(f64::from(MAX_DIMENSION) / width.max(height))
        .min((MAX_PIXELS as f64 / width / height).sqrt());
    let mut w = (width * scale).round().max(1.0) as u32;
    let mut h = (height * scale).round().max(1.0) as u32;
    // Nearest-pixel rounding may push a very large page just over the cap.
    if u64::from(w) * u64::from(h) > MAX_PIXELS {
        w = (width * scale).floor() as u32;
        h = (height * scale).floor() as u32;
    }
    Ok((w, h))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn page_sizes_keep_aspect_and_respect_limits() {
        assert_eq!(raster_size(595.28, 841.89).unwrap(), (1191, 1684));
        assert_eq!(raster_size(5000.0, 1250.0).unwrap(), (8192, 2048));
        assert_eq!(raster_size(6000.0, 6000.0).unwrap(), (5656, 5656));
        assert!(raster_size(f64::NAN, 300.0).is_err());
        assert!(raster_size(220.0, 0.0).is_err());
    }
}
