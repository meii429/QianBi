//! Selection uses text-layer coordinates. Only confirmed edits reach the document.
use crate::rendering::{MAX_TEXT_LENGTH, TextHit};
use eframe::egui::{
    self, Color32, Pos2, Rect, Stroke, StrokeKind,
    text::{CCursor, CCursorRange},
};
use std::ops::Range;

pub(super) fn content_id() -> egui::Id {
    egui::Id::new("document_text")
}

#[derive(Default)]
pub(super) struct Selection {
    pub move_mode: bool,
    pub start: Option<Pos2>,
    edit: Option<Edit>,
    focus_content: bool,
}

struct Edit {
    parts: Vec<Part>,
    highlights: Vec<TextHit>,
    focus: bool,
}

struct Part {
    range: Range<usize>,
    value: String,
}

fn screen_rect(hit: &TextHit, origin: Pos2, zoom: f32) -> Rect {
    let screen = |[x, y]: [u32; 2]| origin + egui::vec2(x as f32, y as f32) * zoom;
    Rect::from_min_max(screen(hit.min), screen(hit.max))
}

/// A drag may start in the margin. Keep a small tolerance for narrow strokes
/// and horizontal drags, but never include ink outside the visible paper.
fn pick(
    hits: &[TextHit],
    origin: Pos2,
    zoom: f32,
    clip: Rect,
    start: Pos2,
    end: Pos2,
) -> Vec<&TextHit> {
    let boxes = hits.iter().filter_map(|hit| {
        let rect = screen_rect(hit, origin, zoom).intersect(clip);
        rect.is_positive().then_some((hit, rect))
    });
    if start.distance(end) < 3.0 {
        return boxes
            .filter(|(_, rect)| rect.distance_sq_to_pos(end) <= 9.0)
            .min_by(|(_, a), (_, b)| {
                let rank =
                    |rect: &Rect| (rect.distance_sq_to_pos(end), rect.center().distance_sq(end));
                rank(a).partial_cmp(&rank(b)).unwrap()
            })
            .map(|(hit, _)| hit)
            .into_iter()
            .collect();
    }
    let area = Rect::from_two_pos(start, end).expand(0.5);
    boxes
        .filter_map(|(hit, rect)| area.intersects(rect).then_some(hit))
        .collect()
}

impl Edit {
    fn new(text: &str, selected: Vec<&TextHit>) -> Self {
        let mut ranges: Vec<Range<usize>> = Vec::new();
        let mut previous_line = None;
        for hit in &selected {
            let range = hit.source.clone();
            let same_line = previous_line.replace(hit.line) == Some(hit.line);
            // Keep spaces between selected words. A rectangle across lines can
            // skip whole prefixes and suffixes so never replace the outer span.
            if let Some(last) = ranges.last_mut().filter(|_| same_line) {
                if text[last.end..range.start]
                    .chars()
                    .all(|ch| matches!(ch, ' ' | '\t' | '　'))
                {
                    last.end = range.end;
                    continue;
                }
            }
            ranges.push(range);
        }
        let parts = ranges
            .into_iter()
            .map(|range| Part {
                value: text[range.clone()].to_owned(),
                range,
            })
            .collect();
        Self {
            parts,
            highlights: selected.into_iter().cloned().collect(),
            focus: true,
        }
    }

    fn replaced(&self, source: &str, delete: bool) -> String {
        let mut result = String::with_capacity(source.len());
        let mut tail = 0;
        for part in &self.parts {
            result.push_str(&source[tail..part.range.start]);
            if !delete {
                result.push_str(&part.value);
            }
            tail = part.range.end;
        }
        result.push_str(&source[tail..]);
        result
    }
}

impl Selection {
    pub fn editing(&self) -> bool {
        self.edit.is_some()
    }

    pub fn clear(&mut self) {
        self.start = None;
        self.edit = None;
    }

    pub fn paint(
        &mut self,
        painter: &egui::Painter,
        hits: &[TextHit],
        origin: Pos2,
        zoom: f32,
        text: &str,
    ) {
        let ctx = painter.ctx();
        let highlight = |hit: &TextHit| {
            let rect = screen_rect(hit, origin, zoom);
            painter.rect(
                rect.expand(1.5),
                2.0,
                Color32::from_rgba_unmultiplied(45, 164, 134, 65),
                Stroke::new(1.0, Color32::from_rgb(26, 128, 105)),
                StrokeKind::Inside,
            );
        };
        if let Some(edit) = &self.edit {
            for hit in &edit.highlights {
                highlight(hit);
            }
            return;
        }
        let Some(start) = self.start else { return };
        let (pointer, released, cancel) = ctx.input(|i| {
            (
                i.pointer.interact_pos(),
                i.pointer.primary_released(),
                i.events.contains(&egui::Event::WindowFocused(false))
                    || i.key_pressed(egui::Key::Escape)
                    || (!i.pointer.primary_down() && !i.pointer.primary_released()),
            )
        });
        if cancel || released {
            self.start = None;
        }
        if cancel {
            return;
        }
        let Some(end) = pointer else { return };
        if start.distance(end) >= 3.0 {
            painter.rect(
                Rect::from_two_pos(start, end),
                1.0,
                Color32::from_rgba_unmultiplied(45, 164, 134, 23),
                Stroke::new(1.0, super::INK),
                StrokeKind::Inside,
            );
        }
        let selected = pick(hits, origin, zoom, painter.clip_rect(), start, end);
        for hit in &selected {
            highlight(hit);
        }
        if released && !selected.is_empty() {
            self.edit = Some(Edit::new(text, selected));
            ctx.request_repaint();
        }
    }

    pub fn show_editor(&mut self, ctx: &egui::Context, source: &mut String, dark: bool) {
        // The modal blocks the source widget through the next layout pass.
        // Restore focus after that pass so Ctrl/Cmd+Z reaches its undo history.
        if std::mem::take(&mut self.focus_content) {
            ctx.memory_mut(|memory| memory.request_focus(content_id()));
            ctx.request_repaint();
        }
        let Some(edit) = &mut self.edit else { return };
        let id = egui::Id::new("preview_edit");
        let area = egui::Modal::default_area(id).anchor(egui::Align2::LEFT_CENTER, [20.0, 0.0]);
        let confirm = ctx.input_mut(|i| i.consume_key(egui::Modifiers::COMMAND, egui::Key::Enter));
        let mut apply = false;
        let mut delete = false;
        let mut cancel = false;
        let response = egui::Modal::new(id)
            .area(area)
            .backdrop_color(Color32::from_black_alpha(36))
            .frame(
                egui::Frame::popup(&ctx.style())
                    .inner_margin(16.0)
                    .corner_radius(10.0),
            )
            .show(ctx, |ui| {
                ui.set_width(300.0);
                ui.horizontal(|ui| {
                    ui.label(
                        egui::RichText::new("编辑所选文字")
                            .strong()
                            .color(super::ink_color(dark)),
                    );
                    ui.small(format!("已选 {} 字", edit.highlights.len()));
                });
                if edit.parts.len() > 1 {
                    ui.small("每个输入框对应一段选中文字");
                }
                egui::ScrollArea::vertical()
                    .id_salt("replacements")
                    .max_height(ctx.content_rect().height() * 0.45)
                    .show(ui, |ui| {
                        for (index, part) in edit.parts.iter_mut().enumerate() {
                            let field_id = id.with(index);
                            if edit.focus {
                                let mut state = egui::text_edit::TextEditState::default();
                                if index == 0 {
                                    state.cursor.set_char_range(Some(CCursorRange::two(
                                        CCursor::new(0),
                                        CCursor::new(part.value.chars().count()),
                                    )));
                                }
                                state.store(ctx, field_id);
                            }
                            let field = ui.add(
                                egui::TextEdit::multiline(&mut part.value)
                                    .id(field_id)
                                    .char_limit(MAX_TEXT_LENGTH)
                                    .desired_rows(1)
                                    .desired_width(f32::INFINITY)
                                    .margin(8.0)
                                    .hint_text("输入替换内容，留空即删除"),
                            );
                            // The click that opens the modal is outside this field.
                            // Request focus after egui has processed that click.
                            if edit.focus && index == 0 {
                                field.request_focus();
                                field.scroll_to_me(Some(egui::Align::Min));
                            }
                        }
                    });
                edit.focus = false;
                let length = edit.parts.iter().fold(source.chars().count(), |n, p| {
                    n - source[p.range.clone()].chars().count() + p.value.chars().count()
                });
                let valid = length <= MAX_TEXT_LENGTH;
                if !valid {
                    ui.colored_label(ui.visuals().error_fg_color, "正文最多 10 万字");
                }
                ui.horizontal(|ui| {
                    delete = ui.button("删除所选").clicked();
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        apply = ui
                            .add_enabled(
                                valid,
                                egui::Button::new(
                                    egui::RichText::new("应用").color(Color32::WHITE),
                                )
                                .fill(super::INK)
                                .min_size(egui::vec2(72.0, 30.0)),
                            )
                            .on_hover_text("Ctrl / ⌘ + Enter")
                            .clicked()
                            || (valid && confirm);
                        cancel = ui.button("取消").clicked();
                    });
                });
            });
        if cancel || response.should_close() {
            self.edit = None;
        } else if apply || delete {
            let result = edit.replaced(source, delete);
            if result != *source {
                let mut state = egui::TextEdit::load_state(ctx, content_id()).unwrap_or_default();
                let mut history = state.undoer();
                let pos = source[..edit.parts[0].range.start].chars().count();
                let old_cursor = state.cursor.char_range().unwrap_or_default();
                history.add_undo(&(old_cursor, std::mem::replace(source, result)));
                state.set_undoer(history);
                state
                    .cursor
                    .set_char_range(Some(CCursorRange::one(CCursor::new(pos))));
                state.store(ctx, content_id());
                self.focus_content = true;
                ctx.request_repaint();
            }
            self.edit = None;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use egui::pos2;

    fn hit(start: usize, x: u32, y: u32) -> TextHit {
        TextHit {
            source: start..start + 3,
            line: y as usize,
            min: [x, y],
            max: [x + 12, y + 14],
        }
    }

    #[test]
    fn click_picks_one_visible_character_at_the_current_scale() {
        let hits = [hit(0, 0, 0), hit(3, 10, 0), hit(6, 22, 0)];
        let origin = pos2(100.0, 200.0);
        let clip = Rect::from_min_max(origin, pos2(111.0, 220.0));
        let click = |x| pick(&hits, origin, 0.5, clip, pos2(x, 204.0), pos2(x, 204.0));
        let nearest = click(105.9);
        assert_eq!(nearest.len(), 1);
        assert_eq!(nearest[0].source, 3..6);
        assert!(click(116.0).is_empty());
    }

    #[test]
    fn first_keystroke_replaces_the_clicked_character_and_confirm_is_undoable() {
        let ctx = egui::Context::default();
        let mut selection = Selection::default();
        let mut source = String::from("星光");
        let hits = [hit(0, 500, 100), hit(3, 515, 100)];
        let point = pos2(507.0, 106.0);
        let pointer = |pressed| egui::Event::PointerButton {
            pos: point,
            button: egui::PointerButton::Primary,
            pressed,
            modifiers: egui::Modifiers::NONE,
        };
        let mut frame = |events| {
            let input = egui::RawInput {
                screen_rect: Some(Rect::from_min_max(Pos2::ZERO, pos2(900.0, 600.0))),
                events,
                ..Default::default()
            };
            let _ = ctx.run(input, |ctx| {
                egui::CentralPanel::default().show(ctx, |ui| {
                    ui.add(egui::TextEdit::multiline(&mut source).id(content_id()));
                });
                if ctx.input(|i| i.pointer.primary_pressed()) {
                    selection.start = Some(point);
                }
                selection.paint(&ctx.debug_painter(), &hits, Pos2::ZERO, 1.0, &source);
                selection.show_editor(ctx, &mut source, false);
            });
        };
        frame(vec![pointer(true)]);
        frame(vec![pointer(false)]);
        frame(vec![]);
        frame(vec![egui::Event::Text("月".into())]);
        frame(vec![egui::Event::Key {
            key: egui::Key::Enter,
            physical_key: None,
            pressed: true,
            repeat: false,
            modifiers: egui::Modifiers::COMMAND,
        }]);
        frame(vec![]);
        assert_eq!(source, "月光");
        assert!(!selection.editing());
        let undo = egui::Event::Key {
            key: egui::Key::Z,
            physical_key: None,
            pressed: true,
            repeat: false,
            modifiers: egui::Modifiers::COMMAND,
        };
        let input = egui::RawInput {
            events: vec![undo],
            ..Default::default()
        };
        let _ = ctx.run(input, |ctx| {
            egui::CentralPanel::default().show(ctx, |ui| {
                ui.add(egui::TextEdit::multiline(&mut source).id(content_id()));
            });
        });
        assert_eq!(source, "星光");
    }

    #[test]
    fn reverse_marquee_edits_only_selected_runs_and_preserves_line_endings() {
        let text = "甲乙 丙丁\r\n春夏秋冬";
        let hits = [
            hit(0, 0, 0),
            hit(3, 15, 0),
            hit(7, 30, 0),
            hit(10, 45, 0),
            hit(15, 0, 20),
            hit(18, 15, 20),
            hit(21, 30, 20),
            hit(24, 45, 20),
        ];
        let selected = pick(
            &hits,
            Pos2::ZERO,
            2.0,
            Rect::EVERYTHING,
            pos2(77.0, 52.0),
            pos2(40.0, 12.0),
        );
        let mut edit = Edit::new(text, selected);
        assert_eq!(edit.parts.len(), 2);
        assert_eq!(edit.parts[0].value, "乙 丙");
        assert_eq!(edit.parts[1].value, "夏秋");
        edit.parts[0].value = "新".into();
        edit.parts[1].value = "长夏".into();
        assert_eq!(edit.replaced(text, false), "甲新丁\r\n春长夏冬");
        assert_eq!(edit.replaced(text, true), "甲丁\r\n春冬");
    }
}
