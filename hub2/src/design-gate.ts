/** Fail-closed design-review gate for UI-touching intakes.
 * Detects UI tasks from explicit flag, UI-centric repo, UI file paths / changed files,
 * or brief signals; idempotently ensures the canonical Design AC; and refuses close
 * without substantive design-review evidence (screenshots or a desktop+mobile review note). */

import { readOnlyBrief } from './merge-gate';

export const DESIGN_AC_CANONICAL =
  'Design review (dakit): before coding, plan the layout (one primary action, minimal clutter, dakit tokens/components); self-review desktop + mobile (360px) screenshots before push; attach desktop and mobile screenshots and a design-review note (or APPROVED designer review) before close.';

export type DesignReviewEvidence = {
  kind: 'design_review';
  verdict: 'approved' | 'changes_requested' | 'rejected';
  screenshots?: string[];
  viewports?: string[];
  review_note?: string;
  reviewed_by?: string;
  reviewed_at?: string;
};

export type UiDetectionInput = {
  project: string;
  title: string;
  text: string;
  acceptance_criteria: string[];
  ui?: boolean | null;
  code_task?: boolean;
  paths?: string[];
  changed_files?: string[];
};

export type UiDetectionResult = {
  ui: boolean;
  reasons: string[];
};

export type DesignGateEvent = {
  note?: string;
  evidence?: Record<string, unknown>;
};

export type DesignGateArtifact = {
  name?: string;
  media_type?: string;
};

export type DesignGateResult = {
  required: boolean;
  ok: boolean;
  problems: string[];
};

const UI_ONLY_REPOS = new Set(['dakit', 'pocketshell', 'agent-dashboard', 'landing-pages']);

const UI_DIR_RE = /(?:^|\/)(?:templates|static|frontend|public|components|pages|views|styles|ui)\//i;
const UI_EXT_RE = /\.(?:css|scss|sass|less|tsx|jsx|vue|svelte|html|jinja|jinja2|njk|hbs|ejs)$/i;
const NON_UI_PATH_RE = /(?:^|\/)public\/cli\//i;

const PATH_TOKEN_RE = /(?:^|[\s(`'"\[])((?:[A-Za-z0-9_.-]+\/)+[A-Za-z0-9_.-]+|[A-Za-z0-9_.-]+\.(?:css|scss|sass|less|tsx|jsx|vue|svelte|html|jinja|jinja2|njk|hbs|ejs))(?=[\s)`'",;:\]]|$)/gi;

const BRIEF_NEGATION_RE =
  /\b(?:no ui changes?|without ui changes?|backend[- ]only|api[- ]only|process[- ]only|process change only|do not redesign|out of (?:this intake'?s )?(?:coding )?scope)\b/i;

const BRIEF_UI_SURFACE_RE =
  /\b(?:web ?page|mobile ?page|landing ?page|redesign|ui\/ux|user interface|frontend|front-end|html template|stylesheet|responsive layout|mobile view|dark theme|light theme|dashboard page|ui component|ui task)\b/i;

const DESIGN_AC_PRESENT_RE =
  /\b(?:design[- ]review|design ac\b|design acceptance|dakit\b.*screenshot|screenshot.*\bdakit\b|(?:desktop|1280).*(?:mobile|360).*screenshot|(?:mobile|360).*(?:desktop|1280).*screenshot)\b/i;

const WEAK_DIFF_ONLY_RE = /\b(?:looks? (?:fine|good|ok) from (?:the )?diff|from the diff only|diff[- ]only)\b/i;
const DESIGN_NOTE_ANCHOR_RE = /\b(?:design[- ]review|design review|dakit|design ac|self[- ]review|approved)\b/i;
const DESKTOP_RE = /\b(?:desktop|1280|1440|wide)\b/i;
const MOBILE_RE = /\b(?:mobile|360|375|390|phone|responsive)\b/i;
const SCREENSHOT_REF_RE = /(?:\.(?:png|jpe?g|webp)\b|\bscreenshot|\bartifact|\bviewports?\b)/i;

export function isUiFilePath(raw: string): boolean {
  const normalized = raw.trim().replace(/\\/g, '/').replace(/^\.\//, '').replace(/^\/+/, '');
  if (!normalized || normalized.length > 500) return false;
  if (NON_UI_PATH_RE.test(normalized)) return false;
  return UI_DIR_RE.test(normalized) || UI_EXT_RE.test(normalized);
}

export function normalizePathList(value: unknown, field: string): { paths?: string[]; error?: string } {
  if (value === undefined) return {};
  if (!Array.isArray(value) || value.length > 200) return { error: `${field} must be an array of up to 200 file paths` };
  const out: string[] = [];
  for (const item of value) {
    if (typeof item !== 'string' || !item.trim() || item.length > 500) {
      return { error: `${field} entries must be non-empty strings (max 500 chars)` };
    }
    out.push(item.trim());
  }
  return { paths: out };
}

export function extractUiPathsFromText(text: string): string[] {
  const found: string[] = [];
  const re = new RegExp(PATH_TOKEN_RE.source, 'gi');
  for (let m = re.exec(text); m; m = re.exec(text)) {
    const candidate = m[1];
    if (candidate && isUiFilePath(candidate) && !found.includes(candidate)) {
      found.push(candidate);
      if (found.length >= 20) break;
    }
  }
  return found;
}

export function isUiRepo(project: string): boolean {
  const slug = project.split('/').pop()?.trim().toLowerCase() ?? '';
  return UI_ONLY_REPOS.has(slug);
}

export function detectUiTask(input: UiDetectionInput): UiDetectionResult {
  const reasons: string[] = [];

  // Explicit changed_files / paths always count when they match UI paths,
  // even if an intake initially had ui: false.
  const explicitPaths = [...(input.paths ?? []), ...(input.changed_files ?? [])];
  const uiExplicitPaths = explicitPaths.filter(isUiFilePath);
  if (uiExplicitPaths.length > 0) {
    reasons.push(`ui_paths:${uiExplicitPaths.slice(0, 3).join(',')}`);
  }

  if (input.ui === true) {
    reasons.push('ui_flag');
  }

  if (input.ui === false) {
    return { ui: uiExplicitPaths.length > 0, reasons };
  }

  const isReadOnly = input.code_task === false || readOnlyBrief(input.title, input.text, input.acceptance_criteria);

  if (!isReadOnly && isUiRepo(input.project)) {
    reasons.push(`ui_repo:${input.project}`);
  }

  const corpus = [input.title, input.text, ...input.acceptance_criteria].join('\n');
  const negated = BRIEF_NEGATION_RE.test(corpus);

  if (!negated && !isReadOnly) {
    const textPaths = extractUiPathsFromText(corpus);
    if (textPaths.length > 0) {
      reasons.push(`brief_ui_paths:${textPaths.slice(0, 3).join(',')}`);
    }
    if (BRIEF_UI_SURFACE_RE.test(corpus)) {
      reasons.push('brief_ui_signal');
    }
  }

  return { ui: reasons.length > 0, reasons };
}

export function hasDesignAc(criteria: string[]): boolean {
  return criteria.some(item => typeof item === 'string' && DESIGN_AC_PRESENT_RE.test(item));
}

export function ensureDesignAc(
  criteria: string[],
  ui: boolean,
  maxCount = 24,
): { criteria: string[]; added: boolean } {
  if (!ui || hasDesignAc(criteria)) return { criteria, added: false };
  if (criteria.length >= maxCount) return { criteria, added: false };
  return { criteria: [...criteria, DESIGN_AC_CANONICAL], added: true };
}

export function designReviewEvidenceShapeError(value: unknown): string | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return 'design_review evidence must be a JSON object';
  const e = value as Record<string, unknown>;
  if (e.kind !== 'design_review') return 'evidence kind must be design_review';
  if (JSON.stringify(e).length > 12_000) return 'design_review evidence is too large';
  if (!['approved', 'changes_requested', 'rejected'].includes(String(e.verdict))) {
    return 'verdict must be approved, changes_requested, or rejected';
  }
  if (e.screenshots !== undefined) {
    if (!Array.isArray(e.screenshots) || e.screenshots.length > 32 || e.screenshots.some(s => typeof s !== 'string' || !s.trim() || s.length > 500)) {
      return 'screenshots must be an array of up to 32 non-empty strings';
    }
  }
  if (e.viewports !== undefined) {
    if (!Array.isArray(e.viewports) || e.viewports.length > 16 || e.viewports.some(s => typeof s !== 'string' || !s.trim() || s.length > 100)) {
      return 'viewports must be an array of up to 16 non-empty strings';
    }
  }
  for (const field of ['review_note', 'reviewed_by', 'reviewed_at'] as const) {
    if (e[field] !== undefined && (typeof e[field] !== 'string' || e[field].length > 2000)) {
      return `${field} must be bounded text`;
    }
  }
  return undefined;
}

function isSubstantiveDesignNote(text: string): boolean {
  const trimmed = text.trim();
  if (trimmed.length < 30) return false;
  if (WEAK_DIFF_ONLY_RE.test(trimmed)) return false;
  if (!DESIGN_NOTE_ANCHOR_RE.test(trimmed)) return false;
  const hasDesktop = DESKTOP_RE.test(trimmed);
  const hasMobile = MOBILE_RE.test(trimmed);
  const hasScreenshot = SCREENSHOT_REF_RE.test(trimmed);
  if (hasDesktop && hasMobile && (hasScreenshot || trimmed.length >= 40)) return true;
  if (/\bAPPROVED\b/.test(trimmed) && hasScreenshot) return true;
  return false;
}

export function extractChangedFilesFromEvents(events: DesignGateEvent[]): string[] {
  const files: string[] = [];
  for (const ev of events) {
    const raw = ev.evidence?.changed_files;
    if (!Array.isArray(raw)) continue;
    for (const item of raw) {
      if (typeof item === 'string' && item.trim() && !files.includes(item.trim())) {
        files.push(item.trim());
        if (files.length >= 200) return files;
      }
    }
  }
  return files;
}

export function evaluateDesignGate(input: {
  ui: boolean;
  artifacts: DesignGateArtifact[];
  events: DesignGateEvent[]; // newest first
  closeNote?: string;
}): DesignGateResult {
  if (!input.ui) return { required: false, ok: true, problems: [] };

  const imageArtifacts = input.artifacts.filter(a => typeof a.media_type === 'string' && a.media_type.startsWith('image/'));

  // 1. Structured design_review records take precedence (newest first).
  for (const ev of input.events) {
    const rec = ev.evidence;
    if (!rec || rec.kind !== 'design_review') continue;
    const verdict = String(rec.verdict ?? '');
    if (verdict === 'changes_requested' || verdict === 'rejected') {
      return {
        required: true,
        ok: false,
        problems: [`Latest design_review verdict is ${verdict}; resolve findings and record an approved design review before closing.`],
      };
    }
    if (verdict === 'approved') {
      const screenshots = Array.isArray(rec.screenshots) ? rec.screenshots.filter(s => typeof s === 'string' && s.trim()) : [];
      const note = typeof rec.review_note === 'string' ? rec.review_note.trim() : '';
      if (screenshots.length > 0 || imageArtifacts.length > 0 || (note.length >= 30 && !WEAK_DIFF_ONLY_RE.test(note))) {
        return { required: true, ok: true, problems: [] };
      }
      return {
        required: true,
        ok: false,
        problems: ['design_review verdict is approved but lacks screenshots or a substantive review_note (>=30 chars).'],
      };
    }
  }

  // 2. Collect text notes from events, session_finished proofs, and close note.
  const notes: string[] = [];
  if (typeof input.closeNote === 'string' && input.closeNote.trim()) notes.push(input.closeNote.trim());
  for (const ev of input.events) {
    if (typeof ev.note === 'string' && ev.note.trim()) notes.push(ev.note.trim());
    const rec = ev.evidence;
    if (rec && (rec.kind === 'session_finished' || rec.kind === 'task_complete')) {
      if (typeof rec.summary === 'string' && rec.summary.trim()) notes.push(rec.summary.trim());
      if (Array.isArray(rec.acceptance)) {
        for (const item of rec.acceptance) {
          if (item && typeof item === 'object' && typeof (item as Record<string, unknown>).proof === 'string') {
            notes.push(String((item as Record<string, unknown>).proof));
          }
        }
      }
    }
  }

  // 3. Uploaded image artifacts: 2+ screenshots (e.g. desktop + mobile), or 1+ paired with a review note.
  if (imageArtifacts.length >= 2) {
    return { required: true, ok: true, problems: [] };
  }
  if (imageArtifacts.length >= 1 && notes.some(n => n.length >= 20 && !WEAK_DIFF_ONLY_RE.test(n) && DESIGN_NOTE_ANCHOR_RE.test(n))) {
    return { required: true, ok: true, problems: [] };
  }

  // 4. Substantive design-review note covering desktop + mobile.
  if (notes.some(isSubstantiveDesignNote)) {
    return { required: true, ok: true, problems: [] };
  }

  return {
    required: true,
    ok: false,
    problems: [
      'UI task cannot close without design-review evidence: attach desktop and mobile screenshots (hub task-artifact) or append a design-review note / structured design_review record (verdict: approved) covering desktop and mobile.',
    ],
  };
}
