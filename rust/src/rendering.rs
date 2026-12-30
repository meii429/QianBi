//! Shared CPU rendering for the desktop editor, CLI and MCP. All coordinates
//! refer to the exported image, independently of the desktop display scale.

use std::{
    collections::{BTreeMap, HashMap, HashSet},
    fs,
    io::{Cursor, Write},
    ops::Range,
    path::{Path, PathBuf},
    sync::Arc,
    time::SystemTime,
};

use anyhow::{Context, Result, bail, ensure};
use fontdue::{Font, FontSettings, Metrics};
use image::{DynamicImage, ImageDecoder, ImageFormat, ImageReader, Pixel, Rgba, RgbaImage};
use rustybuzz::ttf_parser::name_id;
use serde::{Deserialize, Serialize};
use unicode_segmentation::UnicodeSegmentation;

use crate::{assets, pdf};

pub const MAX_DIMENSION: u32 = 8192;
pub const MAX_PIXELS: u64 = 32_000_000;
pub const MAX_TEXT_LENGTH: usize = 100_000;
const MAX_INPUT_BYTES: u64 = 128 * 1024 * 1024;

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct RenderConfig {
    pub text: String,
    pub bg_path: String,
    /// One-based page number for a PDF background.
    pub pdf_page: u32,
    pub font_path: String,
    pub font_size: u32,
    pub font_color: String,
    pub font_weight: u32,
    pub x: u32,
    pub y: u32,
    pub font_spacing: f32,
    pub line_spacing: f32,
    pub rect_width: u32,
    pub rect_height: u32,
    /// Moves glyphs within the unchanged text clipping rectangle.
    pub offset_x: i32,
    pub offset_y: i32,
    /// Per-glyph size variation as a percentage of the base size.
    pub size_jitter: u32,
    /// Per-glyph positional variation in exported pixels.
    pub jitter_x: u32,
    pub jitter_y: u32,
    /// Smooth per-glyph raster deformation as a percentage of the em size.
    pub stroke_jitter: u32,
    /// Stable variation seed shared by preview and export.
    pub seed: u32,
}

impl Default for RenderConfig {
    fn default() -> Self {
        Self {
            text: String::new(),
            bg_path: "builtin:bgs/letter.png".into(),
            pdf_page: 1,
            font_path: "builtin:fonts/hand.ttf".into(),
            font_size: 24,
            font_color: "#202020".into(),
            font_weight: 400,
            x: 80,
            y: 80,
            font_spacing: 0.1,
            line_spacing: 1.4,
            rect_width: 560,
            rect_height: 850,
            offset_x: 0,
            offset_y: 0,
            size_jitter: 0,
            jitter_x: 0,
            jitter_y: 0,
            stroke_jitter: 0,
            seed: 0,
        }
    }
}

impl RenderConfig {
    pub fn validate(&self) -> Result<()> {
        ensure!(
            self.text.chars().count() <= MAX_TEXT_LENGTH,
            "正文最多 {MAX_TEXT_LENGTH} 字符"
        );
        ensure!(self.pdf_page >= 1, "PDF 页码从 1 开始");
        ensure!((1..=200).contains(&self.font_size), "字号应为 1–200 pt");
        ensure!((100..=900).contains(&self.font_weight), "字重应为 100–900");
        ensure!(
            self.x <= MAX_DIMENSION && self.y <= MAX_DIMENSION,
            "坐标不能超过 {MAX_DIMENSION} px"
        );
        ensure!(
            (1..=MAX_DIMENSION).contains(&self.rect_width)
                && (1..=MAX_DIMENSION).contains(&self.rect_height),
            "文字区域宽高应为 1–{MAX_DIMENSION} px"
        );
        ensure!(
            (-8192..=8192).contains(&self.offset_x) && (-8192..=8192).contains(&self.offset_y),
            "文字偏移应为 −8192–8192 px"
        );
        ensure!(self.size_jitter <= 30, "字号随机范围应为 0–30%");
        ensure!(
            self.jitter_x <= 50 && self.jitter_y <= 50,
            "位置随机范围应为 0–50 px"
        );
        ensure!(self.stroke_jitter <= 10, "笔画随机范围应为 0–10%");
        ensure!(self.seed <= 2_147_483_647, "随机种子应为 0–2147483647");
        ensure!(
            self.font_spacing.is_finite() && (-1.0..=2.0).contains(&self.font_spacing),
            "字距应为 -1–2 em"
        );
        ensure!(
            self.line_spacing.is_finite() && (0.1..=5.0).contains(&self.line_spacing),
            "行距应为 0.1–5 倍"
        );
        ensure!(
            !self.font_path.is_empty() && !self.bg_path.is_empty(),
            "字体和纸张不能为空"
        );
        parse_color(&self.font_color)?;
        Ok(())
    }
}

pub fn validate(config: &RenderConfig) -> Result<()> {
    config.validate()
}

/// Qt presets use #AARRGGBB for eight-digit colors. Keep that interpretation.
pub fn parse_color(value: &str) -> Result<[u8; 4]> {
    if value.len() == 9 && value.starts_with('#') {
        let value = u32::from_str_radix(&value[1..], 16).context("无效颜色")?;
        return Ok([
            (value >> 16) as u8,
            (value >> 8) as u8,
            value as u8,
            (value >> 24) as u8,
        ]);
    }
    let color: csscolorparser::Color = value
        .parse()
        .map_err(|_| anyhow::anyhow!("无效颜色：{value}"))?;
    Ok(color.to_rgba8())
}

#[derive(PartialEq)]
struct AssetKey(String, Option<SystemTime>, u64);

fn asset_key(path: &str) -> Result<AssetKey> {
    if path.starts_with("builtin:") || path.starts_with("solid:") {
        return Ok(AssetKey(path.into(), None, 0));
    }
    let path = expand_home(path);
    let metadata = fs::metadata(&path).with_context(|| format!("无法读取：{}", path.display()))?;
    ensure!(metadata.is_file(), "不是文件：{}", path.display());
    ensure!(
        metadata.len() <= MAX_INPUT_BYTES,
        "资源文件不能超过 128 MiB"
    );
    Ok(AssetKey(
        path.to_string_lossy().into_owned(),
        metadata.modified().ok(),
        metadata.len(),
    ))
}

struct LoadedFont {
    key: AssetKey,
    bytes: Vec<u8>,
    font: Font,
    bitmaps: BitmapCache,
}

/// Native-size layers. The preview translates the text texture on the GPU;
/// exports compose these same pixels at the requested integer position.
#[derive(Clone)]
pub struct RenderLayers {
    pub background: Arc<RgbaImage>,
    pub text: Arc<RgbaImage>,
    pub hits: Arc<[TextHit]>,
}

impl RenderLayers {
    pub fn composite(&self, x: u32, y: u32) -> RgbaImage {
        let mut image = self.background.as_ref().clone();
        let width = self.text.width().min(image.width().saturating_sub(x)) as usize;
        let height = self.text.height().min(image.height().saturating_sub(y)) as usize;
        if width == 0 || height == 0 {
            return image;
        }
        let stride = image.width() as usize * 4;
        // Text layers are mostly transparent. Skip those pixels rather than
        // rewriting the entire paper through the generic image overlay loop.
        for (row, source) in self
            .text
            .as_raw()
            .chunks_exact(self.text.width() as usize * 4)
            .take(height)
            .enumerate()
        {
            let offset = (y as usize + row) * stride + x as usize * 4;
            let destination = &mut image.as_mut()[offset..offset + width * 4];
            for (source, destination) in source[..width * 4]
                .chunks_exact(4)
                .zip(destination.chunks_exact_mut(4))
            {
                if source[3] != 0 {
                    Rgba::from_slice_mut(destination).blend(Rgba::from_slice(source));
                }
            }
        }
        image
    }
}

struct CachedText {
    config: RenderConfig,
    dimensions: (u32, u32),
    image: Arc<RgbaImage>,
    hits: Arc<[TextHit]>,
}

/// A shaped cluster's original UTF-8 byte range and visible ink box, relative
/// to the text layer. The upper bound is exclusive, like an image crop.
#[derive(Clone, Debug)]
pub struct TextHit {
    pub source: Range<usize>,
    pub line: usize,
    pub min: [u32; 2],
    pub max: [u32; 2],
}

/// Keep shaping and variation seeds in normalized coordinates, but edits in
/// source coordinates. A tab expands to four spaces, a CRLF to one newline.
fn layout_text(source: &str) -> (String, Vec<usize>) {
    let mut text = String::with_capacity(source.len());
    let mut offsets = Vec::with_capacity(source.len() + 1);
    for (index, cluster) in source.grapheme_indices(true) {
        text.push_str(match cluster {
            "\r\n" | "\r" | "\u{2028}" | "\u{2029}" => "\n",
            "\t" => "    ",
            _ => cluster,
        });
        offsets.resize(text.len(), index);
    }
    offsets.push(source.len());
    (text, offsets)
}

#[derive(Default)]
pub struct Renderer {
    font: Option<LoadedFont>,
    background: Option<(AssetKey, u32, Arc<RgbaImage>)>,
    text: Option<CachedText>,
}

fn validate_dimensions(width: u32, height: u32) -> Result<()> {
    ensure!(
        width > 0
            && height > 0
            && width <= MAX_DIMENSION
            && height <= MAX_DIMENSION
            && u64::from(width) * u64::from(height) <= MAX_PIXELS,
        "图片单边最多 {MAX_DIMENSION} px，总计最多 {MAX_PIXELS} 像素"
    );
    Ok(())
}

/// Unpremultiplied RGBA color, width and height of a generated paper.
pub type SolidPaper = ([u8; 4], u32, u32);

pub fn parse_solid_paper(path: &str) -> Result<Option<SolidPaper>> {
    let Some(solid) = path.strip_prefix("solid:") else {
        return Ok(None);
    };
    let parts: Vec<_> = solid.split(':').collect();
    ensure!(parts.len() == 3, "纯色纸张格式应为 solid:#RRGGBB:宽:高");
    let width = parts[1].parse::<u32>().context("无效纸张宽度")?;
    let height = parts[2].parse::<u32>().context("无效纸张高度")?;
    validate_dimensions(width, height)?;
    Ok(Some((parse_color(parts[0])?, width, height)))
}

pub fn is_pdf(path: &str) -> bool {
    Path::new(path)
        .extension()
        .is_some_and(|ext| ext.eq_ignore_ascii_case("pdf"))
}

pub fn pdf_page_count(path: &str) -> Result<u32> {
    let key = asset_key(path)?;
    pdf::page_count(Path::new(&key.0))
}

fn load_background(path: &str, page: u32) -> Result<RgbaImage> {
    if is_pdf(path) {
        return pdf::render(&expand_home(path), page);
    }
    if let Some((color, width, height)) = parse_solid_paper(path)? {
        return Ok(RgbaImage::from_pixel(width, height, Rgba(color)));
    }
    let bytes = assets::background_bytes(&expand_home(path).to_string_lossy())?;
    ensure!(bytes.len() as u64 <= MAX_INPUT_BYTES, "背景文件过大");
    let mut reader = ImageReader::new(Cursor::new(bytes)).with_guessed_format()?;
    let mut limits = image::Limits::default();
    limits.max_image_width = Some(MAX_DIMENSION);
    limits.max_image_height = Some(MAX_DIMENSION);
    limits.max_alloc = Some(MAX_PIXELS * 8);
    reader.limits(limits);
    let mut decoder = reader
        .into_decoder()
        .context("无法解码背景（支持 PNG、JPEG、WebP、PDF）")?;
    let (width, height) = decoder.dimensions();
    validate_dimensions(width, height)?;
    let orientation = decoder.orientation()?;
    let mut decoded = DynamicImage::from_decoder(decoder)?;
    decoded.apply_orientation(orientation);
    Ok(decoded.into_rgba8())
}

impl Renderer {
    pub fn render(&mut self, config: &RenderConfig) -> Result<RgbaImage> {
        Ok(self.render_layers(config)?.composite(config.x, config.y))
    }

    pub fn render_layers(&mut self, config: &RenderConfig) -> Result<RenderLayers> {
        config.validate()?;
        let bg_key = asset_key(&config.bg_path)?;
        if self
            .background
            .as_ref()
            .is_none_or(|(key, page, _)| *key != bg_key || *page != config.pdf_page)
        {
            let image = load_background(&config.bg_path, config.pdf_page)?;
            self.background = Some((bg_key, config.pdf_page, Arc::new(image)));
        }
        let background = Arc::clone(&self.background.as_ref().unwrap().2);
        let dimensions = (
            config.rect_width.min(background.width()),
            config.rect_height.min(background.height()),
        );
        // Position and paper identity do not change local text pixels. Width is
        // retained for wrapping even when the visible layer is clipped smaller.
        let mut local = config.clone();
        local.x = 0;
        local.y = 0;
        local.bg_path.clear();
        local.pdf_page = 1;
        if config.text.is_empty() {
            if self
                .text
                .as_ref()
                .is_none_or(|cached| cached.config != local)
            {
                self.text = Some(CachedText {
                    config: local,
                    dimensions,
                    image: Arc::new(RgbaImage::new(1, 1)),
                    hits: Arc::default(),
                });
            }
            return Ok(RenderLayers {
                background,
                text: Arc::clone(&self.text.as_ref().unwrap().image),
                hits: Arc::default(),
            });
        }
        let font_key = asset_key(&config.font_path)?;
        if self.font.as_ref().is_none_or(|font| font.key != font_key) {
            let bytes = assets::font_bytes(&expand_home(&config.font_path).to_string_lossy())?;
            ensure!(bytes.len() as u64 <= MAX_INPUT_BYTES, "字体文件过大");
            let font = Font::from_bytes(bytes.as_slice(), FontSettings::default())
                .map_err(|error| anyhow::anyhow!("无法加载字体：{error}"))?;
            self.font = Some(LoadedFont {
                key: font_key,
                bytes,
                font,
                bitmaps: HashMap::new(),
            });
            self.text = None;
        }
        if let Some(cached) = &self.text {
            if cached.config == local && cached.dimensions == dimensions {
                return Ok(RenderLayers {
                    background,
                    text: Arc::clone(&cached.image),
                    hits: Arc::clone(&cached.hits),
                });
            }
        }
        let loaded = self.font.as_mut().unwrap();
        let mut image = RgbaImage::new(dimensions.0, dimensions.1);
        let face = rustybuzz::Face::from_slice(&loaded.bytes, 0).context("无法读取字体轮廓")?;
        let px = config.font_size as f32 * 96.0 / 72.0;
        let metrics = loaded
            .font
            .horizontal_line_metrics(px)
            .context("字体缺少横排度量")?;
        let spacing = LetterSpacing::new(&face, config, px);
        let line_height = metrics.new_line_size * config.line_spacing;
        let color = parse_color(&config.font_color)?;
        let mut baseline = metrics.ascent;
        // An upward offset or jitter can bring later lines into the clip.
        let vertical_margin = px * (config.size_jitter + config.stroke_jitter) as f32 / 100.0
            + config.jitter_y as f32;
        let bottom = image.height() as f32 - config.offset_y as f32 + vertical_margin;
        let (text, offsets) = layout_text(&config.text);
        let mut hits = Vec::new();
        let mut text_offset = 0;
        'paragraphs: for paragraph in text.split('\n') {
            for line in wrap_lines(paragraph, &face, px, spacing, config.rect_width as f32) {
                if baseline - metrics.ascent >= bottom {
                    break 'paragraphs;
                }
                let line_bottom =
                    baseline + config.offset_y as f32 - metrics.descent + vertical_margin;
                if config.offset_y >= 0 || line_bottom >= 0.0 {
                    draw_line(
                        &mut image,
                        &loaded.font,
                        &face,
                        &line,
                        spacing,
                        baseline,
                        &local,
                        color,
                        &mut loaded.bitmaps,
                        &mut hits,
                        &offsets[text_offset..=text_offset + line.len()],
                        text_offset as u32,
                    );
                }
                baseline += line_height;
                text_offset += line.len();
            }
            text_offset += 1; // paragraph separator
        }
        hits.retain(|hit| hit.max[0] > 0);
        let ink_extent = hits.iter().fold((1, 1), |(width, height), hit| {
            (width.max(hit.max[0]), height.max(hit.max[1]))
        });
        // Preserve the local origin, but avoid uploading/compositing unused
        // trailing paper-sized transparent margins for a short note.
        if ink_extent != image.dimensions() {
            let stride = image.width() as usize * 4;
            let cropped_stride = ink_extent.0 as usize * 4;
            let mut pixels = image.into_raw();
            for row in 1..ink_extent.1 as usize {
                pixels.copy_within(
                    row * stride..row * stride + cropped_stride,
                    row * cropped_stride,
                );
            }
            pixels.truncate(cropped_stride * ink_extent.1 as usize);
            pixels.shrink_to_fit();
            image = RgbaImage::from_raw(ink_extent.0, ink_extent.1, pixels).unwrap();
        }
        let text = Arc::new(image);
        let hits: Arc<[TextHit]> = hits.into();
        self.text = Some(CachedText {
            config: local,
            dimensions,
            image: Arc::clone(&text),
            hits: Arc::clone(&hits),
        });
        Ok(RenderLayers {
            background,
            text,
            hits,
        })
    }
}

fn shape(text: &str, face: &rustybuzz::Face<'_>, spacing: LetterSpacing) -> rustybuzz::GlyphBuffer {
    let mut buffer = rustybuzz::UnicodeBuffer::new();
    buffer.push_str(text);
    buffer.guess_segment_properties();
    // Letter spacing applies between grapheme clusters, so discretionary
    // ligatures must not swallow their spacing slots.
    let features = if spacing.latin != 0.0 {
        vec!["liga=0".parse().unwrap(), "clig=0".parse().unwrap()]
    } else {
        Vec::new()
    };
    rustybuzz::shape(face, &features, buffer)
}

#[derive(Clone, Copy)]
struct LetterSpacing {
    regular: f32,
    latin: f32,
}

impl LetterSpacing {
    fn new(face: &rustybuzz::Face<'_>, config: &RenderConfig, px: f32) -> Self {
        let regular = config.font_spacing * px;
        // Match the face itself so renamed copies and built-in presets behave alike.
        let wujia = face.names().into_iter().any(|name| {
            name.name_id == name_id::POST_SCRIPT_NAME
                && name.to_string().as_deref() == Some("WuJiaRui")
        });
        let latin = if wujia {
            // WuJiaRui's 'a' and 'j' overhang their advances by 42 and 90
            // units per 1000 em. Allow for rounding, bold and both neighbours'
            // variations. Use a fixed gap per style so rerolling keeps line breaks.
            let overhang = 0.132 * px + 1.0;
            let scaling = 0.6 * px * config.size_jitter as f32 / 100.0;
            let movement = config.jitter_x as f32 + px * config.stroke_jitter as f32 / 100.0;
            regular.max(overhang + scaling + 2.0 * movement + bold_pixels(config, px) as f32)
        } else {
            regular
        };
        Self { regular, latin }
    }

    fn between(self, text: &str, left: usize, right: usize) -> f32 {
        let bytes = text.as_bytes();
        if bytes[left].is_ascii_alphanumeric() || bytes[right].is_ascii_alphanumeric() {
            self.latin
        } else {
            self.regular
        }
    }
}

fn bold_pixels(config: &RenderConfig, px: f32) -> i32 {
    ((config.font_weight.saturating_sub(400) as f32 / 500.0) * px * 0.035).round() as i32
}

/// Wrap at Unicode word boundaries, falling back to complete grapheme clusters
/// for a word wider than the region. Whitespace remains part of the line.
fn wrap_lines(
    text: &str,
    face: &rustybuzz::Face<'_>,
    px: f32,
    spacing: LetterSpacing,
    width: f32,
) -> Vec<String> {
    if text.is_empty() {
        return vec![String::new()];
    }
    let shaped = shape(text, face, spacing);
    let scale = px / face.units_per_em() as f32;
    let mut advance = BTreeMap::<usize, f32>::new();
    for (info, position) in shaped.glyph_infos().iter().zip(shaped.glyph_positions()) {
        *advance.entry(info.cluster as usize).or_default() += position.x_advance as f32 * scale;
    }
    let units: Vec<(usize, usize, f32)> = text
        .grapheme_indices(true)
        .map(|(start, grapheme)| {
            let end = start + grapheme.len();
            let advance = advance
                .range(start..end)
                .map(|(_, advance)| *advance)
                .sum::<f32>();
            (start, end, advance)
        })
        .collect();
    let breaks: HashSet<usize> = unicode_linebreak::linebreaks(text)
        .map(|(index, _)| index)
        .collect();
    let mut lines = Vec::new();
    let mut start = 0;
    while start < units.len() {
        let mut pen = 0.0;
        let mut cursor = start;
        let mut last_break = None;
        while cursor < units.len() {
            if cursor > start {
                pen += spacing.between(text, units[cursor - 1].0, units[cursor].0);
            }
            let next = pen + units[cursor].2;
            // Keep at least one cluster so even a very narrow region advances.
            if next > width && cursor > start {
                break;
            }
            pen = next;
            cursor += 1;
            if breaks.contains(&units[cursor - 1].1) {
                last_break = Some(cursor);
            }
        }
        if cursor < units.len() {
            cursor = last_break.filter(|end| *end > start).unwrap_or(cursor);
        }
        lines.push(text[units[start].0..units[cursor - 1].1].to_owned());
        start = cursor;
    }
    lines
}

// The cached raster is shared across positions, seeds and stroke variations.
type BitmapCache = HashMap<(u16, u32), (Metrics, Vec<u8>)>;

#[allow(clippy::too_many_arguments)]
fn draw_line(
    image: &mut RgbaImage,
    font: &Font,
    face: &rustybuzz::Face<'_>,
    text: &str,
    spacing: LetterSpacing,
    baseline: f32,
    config: &RenderConfig,
    color: [u8; 4],
    cache: &mut BitmapCache,
    hits: &mut Vec<TextHit>,
    offsets: &[usize],
    text_offset: u32,
) {
    let px = config.font_size as f32 * 96.0 / 72.0;
    let scale = px / face.units_per_em() as f32;
    let shaped = shape(text, face, spacing);
    let mut pen = 0.0;
    let mut previous_cluster = None;
    let bold = bold_pixels(config, px);
    let amplitude = px * config.stroke_jitter as f32 / 100.0;
    let pad = amplitude.ceil() as i32;
    // Sample deformed letters from a double-resolution raster. Round both
    // bounds outwards, retaining the fractional origin for the area filter.
    let density = if pad > 0 { 2 } else { 1 };
    let raster_axis = |start: i32, length: usize| {
        let edge = start.div_euclid(density) - pad;
        let inset = start - edge * density;
        let extent = (length + inset as usize).div_ceil(density as usize) + pad as usize;
        (edge, extent, inset as f32)
    };
    let first_hit = hits.len();
    for (info, position) in shaped.glyph_infos().iter().zip(shaped.glyph_positions()) {
        let cluster = info.cluster as usize;
        let start = offsets[cluster];
        // Keep even blank clusters until the range ends have been resolved.
        if hits.len() == first_hit || hits.last().unwrap().source.start != start {
            hits.push(TextHit {
                source: start..start,
                line: first_hit,
                min: [u32::MAX; 2],
                max: [0; 2],
            });
        }
        let hit = hits.last_mut().unwrap();
        if let Some(previous) = previous_cluster.filter(|&index| index != cluster) {
            pen += spacing.between(text, previous, cluster);
        }
        previous_cluster = Some(cluster);
        // Use the source cluster rather than the glyph ID or visible line number:
        // combining marks stay together and reflow does not reroll the handwriting.
        let key = u64::from(config.seed) << 32 | u64::from(text_offset + info.cluster);
        let size_delta = random_signed(key, 0) * config.size_jitter as f32 / 100.0;
        let advance = position.x_advance as f32 * scale;
        let origin_x = pen + position.x_offset as f32 * scale - advance * size_delta * 0.5
            + random_signed(key, 1) * config.jitter_x as f32;
        let origin_y = baseline - position.y_offset as f32 * scale
            + px * size_delta * 0.35
            + random_signed(key, 2) * config.jitter_y as f32;
        pen += advance;

        // Keep the original raster at zero variation. Quarter-pixel size steps
        // bound the number of distinct rasters for repeated characters.
        let glyph_px = if config.size_jitter == 0 {
            px
        } else {
            (px * (1.0 + size_delta) * 4.0).round().max(4.0) / 4.0
        };
        let glyph_id = info.glyph_id as u16;
        let raster_px = glyph_px * density as f32;
        let cache_key = (glyph_id, raster_px.to_bits());
        // Aim for at most 32 MiB of cached em squares, even at large sizes.
        let cache_limit = 512.min((32.0 * 1024.0 * 1024.0 / (raster_px * raster_px)) as usize);
        if cache.len() >= cache_limit && !cache.contains_key(&cache_key) {
            cache.clear();
        }
        let (metrics, bitmap) = cache
            .entry(cache_key)
            .or_insert_with(|| font.rasterize_indexed(glyph_id, raster_px));
        let (bearing_x, width, inset_x) = raster_axis(metrics.xmin, metrics.width);
        let (bearing_y, height, inset_y) =
            raster_axis(-metrics.ymin - metrics.height as i32, metrics.height);
        let left = origin_x.round() as i32 + config.offset_x + bearing_x;
        let top = origin_y.round() as i32 + config.offset_y + bearing_y;
        if bitmap.is_empty()
            || color[3] == 0
            || left >= image.width() as i32
            || top >= image.height() as i32
            || left + width as i32 + bold <= 0
            || top + height as i32 <= 0
        {
            continue;
        }
        let deformed = (pad > 0).then(|| {
            deform_bitmap(
                bitmap,
                metrics,
                (width, height),
                (inset_x, inset_y),
                amplitude,
                glyph_px,
                key,
            )
        });
        let pixels = deformed.as_deref().unwrap_or(bitmap);
        for (row, coverages) in pixels.chunks_exact(width).enumerate() {
            let y = top + row as i32;
            if y < 0 || y >= image.height() as i32 {
                continue;
            }
            for (column, &coverage) in coverages.iter().enumerate() {
                if coverage == 0 {
                    continue;
                }
                for shift in 0..=bold {
                    let x = left + column as i32 + shift;
                    if x < 0 || x >= image.width() as i32 {
                        continue;
                    }
                    let (x, y) = (x as u32, y as u32);
                    blend(image.get_pixel_mut(x, y), color, coverage);
                    hit.min = [hit.min[0].min(x), hit.min[1].min(y)];
                    hit.max = [hit.max[0].max(x + 1), hit.max[1].max(y + 1)];
                }
            }
        }
    }
    // Shaping can produce several glyphs per cluster, ligatures or RTL order.
    let line_hits = &mut hits[first_hit..];
    line_hits.sort_unstable_by_key(|hit| hit.source.start);
    let mut end = offsets[text.len()];
    for hit in line_hits.iter_mut().rev() {
        hit.source.end = end;
        end = hit.source.start;
    }
}

// SplitMix64 with a distinct channel for each independent variation.
fn random_signed(key: u64, channel: u64) -> f32 {
    let mut value = key.wrapping_add((channel + 1).wrapping_mul(0x9e37_79b9_7f4a_7c15));
    value = (value ^ (value >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    value = (value ^ (value >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    value ^= value >> 31;
    (value as u32 as f32 / u32::MAX as f32) * 2.0 - 1.0
}

/// Inverse-map a 4×4 displacement field so touching strokes stay connected.
/// Keep the grid at least one em wide even on punctuation and narrow glyphs.
fn deform_bitmap(
    bitmap: &[u8],
    metrics: &Metrics,
    (width, height): (usize, usize),
    (inset_x, inset_y): (f32, f32),
    amplitude: f32,
    em: f32,
    key: u64,
) -> Vec<u8> {
    let mut controls = [(0.0, 0.0); 16];
    for (i, point) in controls.iter_mut().enumerate() {
        let channel = 3 + i as u64 * 2;
        *point = (
            random_signed(key, channel) * amplitude,
            random_signed(key, channel + 1) * amplitude,
        );
    }
    let step = 3.0 / em.max(metrics.width.max(metrics.height) as f32 * 0.5);
    let grid_axis = |coord: usize, length: usize| {
        let centered = coord as f32 - (length - 1) as f32 * 0.5;
        let position = (centered * step + 1.5).clamp(0.0, 3.0);
        let cell = (position as usize).min(2);
        (cell, position - cell as f32)
    };
    let mut output = vec![0_u8; width * height];
    for y in 0..height {
        let (row, v) = grid_axis(y, height);
        for x in 0..width {
            let (col, u) = grid_axis(x, width);
            let i = row * 4 + col;
            let top = lerp2(controls[i], controls[i + 1], u);
            let bottom = lerp2(controls[i + 4], controls[i + 5], u);
            let (dx, dy) = lerp2(top, bottom, v);
            let sx = (x as f32 - dx) * 2.0 - inset_x;
            let sy = (y as f32 - dy) * 2.0 - inset_y;
            output[y * width + x] = sample_coverage(bitmap, metrics, sx, sy);
        }
    }
    output
}

fn lerp2(a: (f32, f32), b: (f32, f32), t: f32) -> (f32, f32) {
    (a.0 + (b.0 - a.0) * t, a.1 + (b.1 - a.1) * t)
}

fn sample_coverage(bitmap: &[u8], metrics: &Metrics, x: f32, y: f32) -> u8 {
    // Mix edge samples with transparent pixels, including the padded border.
    let sample = |col: i32, row: i32| {
        if (col as usize) < metrics.width && (row as usize) < metrics.height {
            bitmap[row as usize * metrics.width + col as usize] as f32
        } else {
            0.0
        }
    };
    let x0 = x.floor() as i32;
    let y0 = y.floor() as i32;
    let tx = x - x0 as f32;
    let ty = y - y0 as f32;
    // Integrate a 2×2 square starting at (x, y). A fractional start covers
    // part of the first and last cells, and the entire one between them.
    let row = |y| sample(x0, y) * (1.0 - tx) + sample(x0 + 1, y) + sample(x0 + 2, y) * tx;
    let sum = row(y0) * (1.0 - ty) + row(y0 + 1) + row(y0 + 2) * ty;
    (sum * 0.25).round() as u8
}

fn blend(destination: &mut Rgba<u8>, source: [u8; 4], coverage: u8) {
    let alpha = f32::from(source[3]) / 255.0 * f32::from(coverage) / 255.0;
    let old_alpha = f32::from(destination[3]) / 255.0;
    let combined = alpha + old_alpha * (1.0 - alpha);
    if combined == 0.0 {
        return;
    }
    for channel in 0..3 {
        destination[channel] = ((f32::from(source[channel]) * alpha
            + f32::from(destination[channel]) * old_alpha * (1.0 - alpha))
            / combined)
            .round() as u8;
    }
    destination[3] = (combined * 255.0).round() as u8;
}

pub fn render_image(config: &RenderConfig) -> Result<RgbaImage> {
    Renderer::default().render(config)
}

fn expand_home(value: &str) -> PathBuf {
    if value == "~" || value.starts_with("~/") || value.starts_with("~\\") {
        if let Some(home) = std::env::var_os("HOME").or_else(|| std::env::var_os("USERPROFILE")) {
            return PathBuf::from(home).join(value.get(2..).unwrap_or(""));
        }
    }
    PathBuf::from(value)
}

fn absolute(path: &Path) -> Result<PathBuf> {
    std::path::absolute(expand_home(&path.to_string_lossy())).context("无法解析文件路径")
}

pub fn load_preset(path: &Path) -> Result<RenderConfig> {
    let path = absolute(path)?;
    ensure!(fs::metadata(&path)?.len() <= 2_000_000, "预设不能超过 2 MB");
    let mut config: RenderConfig =
        serde_json::from_slice(&fs::read(&path)?).context("无效的 JSON 预设")?;
    for value in [&mut config.font_path, &mut config.bg_path] {
        if !value.starts_with("builtin:") && !value.starts_with("solid:") {
            let asset = expand_home(value);
            *value = absolute(&path.parent().unwrap().join(asset))?
                .to_string_lossy()
                .into_owned();
        }
    }
    config.validate()?;
    Ok(config)
}

fn output_file(path: &Path, overwrite: bool) -> Result<(PathBuf, tempfile::NamedTempFile)> {
    let path = absolute(path)?;
    ensure!(path.file_name().is_some(), "输出路径需要包含文件名");
    ensure!(
        overwrite || !path.exists(),
        "文件已存在：{}（请明确允许覆盖）",
        path.display()
    );
    let parent = path.parent().context("无效输出目录")?;
    fs::create_dir_all(parent)?;
    let temporary = tempfile::NamedTempFile::new_in(parent)?;
    Ok((path, temporary))
}

fn commit_file(path: PathBuf, file: tempfile::NamedTempFile, overwrite: bool) -> Result<PathBuf> {
    file.as_file().sync_all()?;
    if overwrite {
        file.persist(&path)?;
    } else {
        file.persist_noclobber(&path)?;
    }
    Ok(path)
}

pub fn save_preset(config: &RenderConfig, path: &Path, overwrite: bool) -> Result<PathBuf> {
    config.validate()?;
    ensure!(
        path.extension()
            .and_then(|extension| extension.to_str())
            .is_some_and(|extension| extension.eq_ignore_ascii_case("json")),
        "预设文件必须使用 .json 扩展名"
    );
    let (path, mut temporary) = output_file(path, overwrite)?;
    let mut saved = config.clone();
    for value in [&mut saved.font_path, &mut saved.bg_path] {
        if !value.starts_with("builtin:") && !value.starts_with("solid:") {
            let asset = absolute(Path::new(value))?;
            *value = asset
                .strip_prefix(path.parent().unwrap())
                .unwrap_or(&asset)
                .to_string_lossy()
                .into_owned();
        }
    }
    serde_json::to_writer_pretty(&mut temporary, &saved)?;
    temporary.write_all(b"\n")?;
    commit_file(path, temporary, overwrite)
}

pub fn save_image(image: &RgbaImage, path: &Path, overwrite: bool) -> Result<PathBuf> {
    validate_dimensions(image.width(), image.height())?;
    let format = match path
        .extension()
        .and_then(|value| value.to_str())
        .unwrap_or("")
        .to_ascii_lowercase()
        .as_str()
    {
        "png" => ImageFormat::Png,
        "jpg" | "jpeg" => ImageFormat::Jpeg,
        "webp" => ImageFormat::WebP,
        _ => bail!("图片输出支持 PNG、JPG/JPEG 和 WebP"),
    };
    let (path, mut temporary) = output_file(path, overwrite)?;
    let output = if format == ImageFormat::Jpeg {
        // JPEG has no alpha channel; flatten transparent paper onto white.
        let rgb = image::RgbImage::from_fn(image.width(), image.height(), |x, y| {
            let pixel = image.get_pixel(x, y);
            let alpha = u32::from(pixel[3]);
            image::Rgb(std::array::from_fn(|index| {
                ((u32::from(pixel[index]) * alpha + 255 * (255 - alpha) + 127) / 255) as u8
            }))
        });
        DynamicImage::ImageRgb8(rgb)
    } else {
        DynamicImage::ImageRgba8(image.clone())
    };
    output.write_to(&mut temporary, format)?;
    commit_file(path, temporary, overwrite)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample() -> RenderConfig {
        RenderConfig {
            text: "你好，千笔！\n  Plain <text> & spaces".into(),
            bg_path: "solid:#ffffff:360:240".into(),
            x: 20,
            y: 20,
            rect_width: 180,
            rect_height: 120,
            ..Default::default()
        }
    }

    #[test]
    fn solid_paper_parser_preserves_argb_and_validates_dimensions() {
        assert_eq!(parse_solid_paper("builtin:bgs/letter.png").unwrap(), None);
        assert_eq!(
            parse_solid_paper("solid:#12ab34:200:300").unwrap(),
            Some(([0x12, 0xab, 0x34, 255], 200, 300))
        );
        assert_eq!(
            parse_solid_paper("solid:#8012ab34:200:300").unwrap(),
            Some(([0x12, 0xab, 0x34, 128], 200, 300))
        );
        assert_eq!(
            parse_solid_paper("solid:transparent:1:2").unwrap(),
            Some(([0, 0, 0, 0], 1, 2))
        );
        for invalid in [
            "solid:#ffffff:200",
            "solid:#ffffff:200:300:400",
            "solid:#ffffff:zero:300",
            "solid:#ffffff:200:zero",
            "solid:#ffffff:0:300",
            "solid:#ffffff:8193:1",
            "solid:#ffffff:8192:8192",
            "solid:not-a-color:200:300",
        ] {
            assert!(parse_solid_paper(invalid).is_err(), "{invalid}");
        }
    }

    #[test]
    fn render_clips_to_region_and_preserves_paper() {
        let config = sample();
        let image = render_image(&config).unwrap();
        assert_eq!(image.dimensions(), (360, 240));
        let mut ink = 0;
        for (x, y, pixel) in image.enumerate_pixels() {
            if *pixel != Rgba([255; 4]) {
                ink += 1;
                assert!((20..200).contains(&x) && (20..140).contains(&y));
            }
        }
        assert!(ink > 100);
        let mut empty = config;
        empty.text.clear();
        assert!(
            render_image(&empty)
                .unwrap()
                .pixels()
                .all(|pixel| *pixel == Rgba([255; 4]))
        );
    }

    #[test]
    fn preview_hits_follow_original_graphemes_through_wrapping_and_clipping() {
        let mut renderer = Renderer::default();
        let mut config = RenderConfig {
            text: "甲乙丙丁\r\n戊\t己\u{2028}a\u{301}冬".into(),
            rect_width: 86,
            rect_height: 240,
            line_spacing: 1.0,
            offset_x: 2,
            jitter_x: 1,
            jitter_y: 2,
            size_jitter: 5,
            stroke_jitter: 3,
            ..sample()
        };
        let layers = renderer.render_layers(&config).unwrap();
        let hits = &layers.hits;
        let words: Vec<_> = hits
            .iter()
            .map(|hit| &config.text[hit.source.clone()])
            .collect();
        assert_eq!(
            words,
            ["甲", "乙", "丙", "丁", "戊", "己", "a\u{301}", "冬"]
        );
        assert_ne!(hits[0].line, hits[3].line);
        for hit in hits.iter() {
            assert!(hit.min[0] < hit.max[0] && hit.max[0] <= config.rect_width);
            assert!(hit.min[1] < hit.max[1] && hit.max[1] <= config.rect_height);
            assert!(
                (hit.min[1]..hit.max[1])
                    .any(|y| (hit.min[0]..hit.max[0]).any(|x| layers.text.get_pixel(x, y)[3] != 0))
            );
        }
        config.x += 20;
        let moved = renderer.render_layers(&config).unwrap();
        assert!(Arc::ptr_eq(hits, &moved.hits));
        config.rect_height = 35;
        let clipped = renderer.render_layers(&config).unwrap();
        assert!(clipped.hits.len() < hits.len());
        assert!(clipped.hits.iter().all(|hit| hit.max[1] <= 35));
        config.text.clear();
        assert!(renderer.render_layers(&config).unwrap().hits.is_empty());
    }

    #[test]
    fn wrapping_preserves_all_text_and_latin_words() {
        let bytes = assets::font_bytes("builtin:fonts/hand.ttf").unwrap();
        let face = rustybuzz::Face::from_slice(&bytes, 0).unwrap();
        let spacing = LetterSpacing::new(&face, &sample(), 32.0);
        for text in [
            "hello world 你好世界",
            "averylongwordwithoutspaces",
            "  a <b> & c  ",
            "e\u{301}e\u{301}e\u{301}",
        ] {
            let lines = wrap_lines(text, &face, 32.0, spacing, 30.0);
            assert_eq!(lines.concat(), text);
            assert!(lines.len() > 1);
            assert!(lines.iter().all(|line| !line.starts_with('\u{301}')));
        }
        assert_eq!(wrap_lines("", &face, 32.0, spacing, 90.0), vec![""]);
    }

    #[test]
    fn wujia_alphanumerics_keep_separate_ink_and_wrap_at_the_drawn_width() {
        let mut config = RenderConfig {
            font_path: "builtin:fonts/未知手写体_1.ttf".into(),
            text: "0123456789aAjtMW1l".into(),
            font_size: 24,
            bg_path: "solid:#ffffff:640:180".into(),
            rect_width: 640,
            rect_height: 180,
            x: 0,
            y: 0,
            ..sample()
        };
        let bytes = assets::font_bytes(&config.font_path).unwrap();
        let face = rustybuzz::Face::from_slice(&bytes, 0).unwrap();
        let mut renderer = Renderer::default();
        for spacing in [0.1, 0.0, -0.2, -0.35] {
            config.font_spacing = spacing;
            for natural in [false, true] {
                config.size_jitter = if natural { 6 } else { 0 };
                config.stroke_jitter = if natural { 3 } else { 0 };
                config.jitter_x = u32::from(natural);
                let image = renderer.render(&config).unwrap();
                let mut previous = false;
                let mut groups = 0;
                for x in 0..image.width() {
                    let ink = (0..image.height()).any(|y| image[(x, y)][0] < 165);
                    if ink && !previous {
                        groups += 1;
                    }
                    previous = ink;
                }
                assert_eq!(
                    groups,
                    config.text.len(),
                    "spacing {spacing}, natural {natural}"
                );
            }
        }
        let spacing = LetterSpacing::new(&face, &config, 32.0);
        assert_eq!(spacing.between("文字", 0, 3), config.font_spacing * 32.0);
        let lines = wrap_lines("111111", &face, 32.0, spacing, 40.0);
        assert_eq!(lines, ["111", "111"]);
        config.text = "111111".into();
        config.rect_width = 40;
        let wrapped = renderer.render(&config).unwrap();
        assert!(wrapped.rows().skip(48).flatten().any(|p| p[0] < 165));
        let other = assets::font_bytes("builtin:fonts/hand.ttf").unwrap();
        let other = rustybuzz::Face::from_slice(&other, 0).unwrap();
        let original = LetterSpacing::new(&other, &config, 32.0);
        assert_eq!(original.between("a1", 0, 1), config.font_spacing * 32.0);
    }

    #[test]
    fn presets_round_trip_and_reject_bad_values() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("preset.json");
        let config = RenderConfig {
            offset_x: -7,
            offset_y: 10,
            size_jitter: 4,
            jitter_x: 1,
            jitter_y: 2,
            stroke_jitter: 5,
            seed: 42,
            ..sample()
        };
        save_preset(&config, &path, false).unwrap();
        assert_eq!(load_preset(&path).unwrap(), config);
        assert!(save_preset(&config, &path, false).is_err());
        let invalid = directory.path().join("preset.png");
        assert!(save_preset(&config, &invalid, true).is_err());
        assert!(!invalid.exists());
        fs::write(&path, b"{}").unwrap();
        assert_eq!(load_preset(&path).unwrap(), RenderConfig::default());
        for invalid in [
            r#"{"offset_x":-8193}"#,
            r#"{"stroke_jitter":11}"#,
            r#"{"seed":2147483648}"#,
        ] {
            fs::write(&path, invalid).unwrap();
            assert!(load_preset(&path).is_err());
        }
        let mut bad = config;
        bad.line_spacing = f32::NAN;
        assert!(render_image(&bad).is_err());
        fs::write(&path, br#"{"font_size": 0}"#).unwrap();
        assert!(load_preset(&path).is_err());
        fs::write(&path, br#"{"surprise": true}"#).unwrap();
        assert!(load_preset(&path).is_err());
        assert!(load_background("solid:#fff:8192:8192", 1).is_err());
    }

    #[test]
    fn exports_are_real_formats_and_do_not_clobber() {
        let directory = tempfile::tempdir().unwrap();
        let image = render_image(&sample()).unwrap();
        for (extension, format) in [
            ("png", ImageFormat::Png),
            ("jpg", ImageFormat::Jpeg),
            ("webp", ImageFormat::WebP),
        ] {
            let path = directory.path().join(format!("image.{extension}"));
            save_image(&image, &path, false).unwrap();
            let before = fs::read(&path).unwrap();
            assert_eq!(image::guess_format(&before).unwrap(), format);
            assert!(save_image(&image, &path, false).is_err());
            assert_eq!(fs::read(&path).unwrap(), before);
            assert_eq!(
                image::load_from_memory(&before)
                    .unwrap()
                    .into_rgba8()
                    .dimensions(),
                image.dimensions()
            );
        }
    }

    #[test]
    fn transparent_paper_and_jpeg_white_composite() {
        let config = RenderConfig {
            text: String::new(),
            bg_path: "solid:transparent:10:10".into(),
            ..Default::default()
        };
        let image = render_image(&config).unwrap();
        assert_eq!(image.get_pixel(0, 0)[3], 0);
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("white.jpg");
        save_image(&image, &path, false).unwrap();
        assert_eq!(
            image::open(path).unwrap().into_rgb8().get_pixel(0, 0).0,
            [255; 3]
        );
        assert_eq!(parse_color("#80203040").unwrap(), [32, 48, 64, 128]);
    }

    #[test]
    fn every_bundled_font_renders_and_spacing_changes_pixels() {
        let mut renderer = Renderer::default();
        let mut config = sample();
        config.text = "你好，世界！".into();
        for name in assets::FONT_NAMES {
            config.font_path = format!("builtin:fonts/{name}");
            let image = renderer.render(&config).unwrap();
            assert!(
                image.pixels().any(|pixel| *pixel != Rgba([255; 4])),
                "{name}"
            );
        }
        config.font_path = "builtin:fonts/hand.ttf".into();
        let original = renderer.render(&config).unwrap();
        config.font_spacing = 0.4;
        assert_ne!(original, renderer.render(&config).unwrap());
        config.font_spacing = 0.1;
        config.font_weight = 900;
        assert_ne!(original, renderer.render(&config).unwrap());
    }

    #[test]
    fn translating_layers_reuses_pixels_and_matches_export() {
        let mut renderer = Renderer::default();
        let mut config = sample();
        let first = renderer.render_layers(&config).unwrap();
        config.x += 19;
        config.y += 13;
        let moved = renderer.render_layers(&config).unwrap();
        assert!(Arc::ptr_eq(&first.background, &moved.background));
        assert!(Arc::ptr_eq(&first.text, &moved.text));
        assert_eq!(
            moved.composite(config.x, config.y),
            renderer.render(&config).unwrap()
        );
        let mut reference = moved.background.as_ref().clone();
        image::imageops::overlay(
            &mut reference,
            moved.text.as_ref(),
            i64::from(config.x),
            i64::from(config.y),
        );
        assert_eq!(moved.composite(config.x, config.y), reference);
        let exported = renderer.render(&config).unwrap();
        for (x, y, pixel) in exported.enumerate_pixels() {
            if *pixel != Rgba([255; 4]) {
                assert!((config.x..config.x + config.rect_width).contains(&x));
                assert!((config.y..config.y + config.rect_height).contains(&y));
            }
        }
        config.x = 8192;
        assert!(
            renderer
                .render(&config)
                .unwrap()
                .pixels()
                .all(|p| *p == Rgba([255; 4]))
        );
    }

    #[test]
    fn switching_pdf_pages_updates_paper_and_reuses_text() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("信纸 模板.PDF");
        fs::write(&path, include_bytes!("../../tests/fixtures/two-pages.pdf")).unwrap();
        let mut config = sample();
        config.bg_path = path.to_string_lossy().into_owned();
        assert_eq!(pdf_page_count(&config.bg_path).unwrap(), 2);

        let mut renderer = Renderer::default();
        let first = renderer.render_layers(&config).unwrap();
        assert_eq!(first.background.dimensions(), (594, 840));
        assert_eq!(first.background[(297, 420)], Rgba([255, 0, 0, 255]));
        config.pdf_page = 2;
        let second = renderer.render_layers(&config).unwrap();
        assert_eq!(second.background[(297, 420)], Rgba([0, 0, 255, 255]));
        assert_eq!(second.background[(0, 0)], Rgba([255; 4]));
        assert!(Arc::ptr_eq(&first.text, &second.text));

        let preset = directory.path().join("paper.json");
        save_preset(&config, &preset, false).unwrap();
        let restored = load_preset(&preset).unwrap();
        assert_eq!(restored.pdf_page, 2);
        assert_eq!(
            renderer.render(&restored).unwrap(),
            second.composite(config.x, config.y)
        );
        config.pdf_page = 3;
        assert!(renderer.render(&config).is_err());
    }

    #[test]
    fn text_cache_tracks_style_and_dimensions_but_not_paper_color() {
        let mut renderer = Renderer::default();
        let mut config = sample();
        let first = renderer.render_layers(&config).unwrap();
        config.bg_path = "solid:#102030:360:240".into();
        let recolored_paper = renderer.render_layers(&config).unwrap();
        assert!(!Arc::ptr_eq(&first.background, &recolored_paper.background));
        assert!(Arc::ptr_eq(&first.text, &recolored_paper.text));
        config.font_color = "#80336699".into();
        let ink = renderer.render_layers(&config).unwrap();
        assert!(!Arc::ptr_eq(&first.text, &ink.text));
        assert_ne!(first.text, ink.text);
        let mut reference = ink.background.as_ref().clone();
        image::imageops::overlay(&mut reference, ink.text.as_ref(), 330, 220);
        assert_eq!(ink.composite(330, 220), reference);
        config.font_size = 200;
        assert_eq!(
            renderer.render(&config).unwrap(),
            render_image(&config).unwrap()
        );
        config.font_size = 24;
        assert_eq!(
            renderer.render(&config).unwrap(),
            render_image(&config).unwrap()
        );
        config.font_color = "transparent".into();
        let invisible = renderer.render_layers(&config).unwrap();
        assert_eq!(invisible.text.dimensions(), (1, 1));
        assert_eq!(invisible.composite(0, 0), *invisible.background);
        config.bg_path = "solid:transparent:16:20".into();
        config.font_color = "#80336699".into();
        config.font_size = 200;
        config.rect_width = 8192;
        config.rect_height = 8192;
        config.x = 0;
        config.y = 0;
        let small = renderer.render_layers(&config).unwrap();
        assert!(small.text.width() <= 16 && small.text.height() <= 20);
        assert_eq!(small.composite(0, 0).dimensions(), (16, 20));
    }

    #[test]
    fn seeded_glyph_variation_is_repeatable_and_changes_each_effect() {
        let mut renderer = Renderer::default();
        let config = RenderConfig {
            text: "同同同".into(),
            font_spacing: 0.0,
            ..sample()
        };
        let original = renderer.render(&config).unwrap();
        for mut varied in [
            RenderConfig {
                size_jitter: 25,
                ..config.clone()
            },
            RenderConfig {
                jitter_x: 12,
                jitter_y: 9,
                ..config.clone()
            },
            RenderConfig {
                stroke_jitter: 5,
                ..config.clone()
            },
        ] {
            let first = renderer.render(&varied).unwrap();
            assert_ne!(first, original);
            varied.seed = 1;
            assert_ne!(first, renderer.render(&varied).unwrap());
            varied.seed = 0;
            assert_eq!(first, renderer.render(&varied).unwrap());
        }

        // With a fixed 32 px advance, only the local deformation varies.
        let cells = |image: &RgbaImage| {
            (0..3)
                .map(|i| {
                    image::imageops::crop_imm(image, config.x + 32 * i, config.y, 32, 40)
                        .to_image()
                        .into_raw()
                })
                .collect::<HashSet<_>>()
        };
        assert_eq!(cells(&original).len(), 1);
        let varied = RenderConfig {
            stroke_jitter: 5,
            ..config.clone()
        };
        assert_eq!(cells(&renderer.render(&varied).unwrap()).len(), 3);
    }

    #[test]
    fn configured_text_offset_moves_glyphs_inside_the_same_clip() {
        let mut renderer = Renderer::default();
        let mut config = sample();
        config.text = "星".into();
        let base = renderer.render(&config).unwrap();
        config.offset_x = 17;
        config.offset_y = 11;
        let moved = renderer.render(&config).unwrap();
        assert_ne!(base, moved);
        for (x, y, pixel) in moved.enumerate_pixels() {
            if *pixel != Rgba([255; 4]) {
                assert!((config.x..config.x + config.rect_width).contains(&x));
                assert!((config.y..config.y + config.rect_height).contains(&y));
            }
        }
        config.offset_x = -17;
        config.offset_y = -11;
        assert_ne!(base, renderer.render(&config).unwrap());
        config.text = "\n星".into();
        config.rect_height = 38;
        config.offset_x = 0;
        config.offset_y = -45;
        let second_line = renderer.render(&config).unwrap();
        assert!(second_line.pixels().any(|p| *p != Rgba([255; 4])));
    }
}
