"""Excel (.xlsx) and CSV question importer + downloadable templates for Vaani Quizzes."""
from __future__ import annotations

import csv
import io
from typing import Dict, List, Tuple

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

HEADER_ALIASES = {
    'question': 'question_text',
    'question text': 'question_text',
    'question_text': 'question_text',
    'q': 'question_text',
    'type': 'question_type',
    'question type': 'question_type',
    'question_type': 'question_type',
    'option a': 'option_a',
    'option_a': 'option_a',
    'a': 'option_a',
    'option 1': 'option_a',
    'option b': 'option_b',
    'option_b': 'option_b',
    'b': 'option_b',
    'option 2': 'option_b',
    'option c': 'option_c',
    'option_c': 'option_c',
    'c': 'option_c',
    'option 3': 'option_c',
    'option d': 'option_d',
    'option_d': 'option_d',
    'd': 'option_d',
    'option 4': 'option_d',
    'correct': 'correct_option',
    'correct answer': 'correct_option',
    'correct_answer': 'correct_option',
    'correct option': 'correct_option',
    'correct_option': 'correct_option',
    'answer': 'correct_option',
    'ans': 'correct_option',
    'points': 'points',
    'marks': 'points',
    'score': 'points',
    'explanation': 'explanation',
    'note': 'explanation',
    'rationale': 'explanation',
}

TEMPLATE_COLUMNS = [
    'Question',
    'Type',
    'Option A',
    'Option B',
    'Option C',
    'Option D',
    'Correct Answer',
    'Points',
    'Explanation',
]

SAMPLE_ROWS = [
    [
        'What is the standard first response time SLA for a new high-priority enquiry?',
        'MCQ',
        'Within 5 minutes',
        'Within 2 hours',
        'Within 24 hours',
        'End of week',
        'A',
        1,
        'Fast first response significantly improves lead conversion rates.',
    ],
    [
        'Every active shift must be ended manually before leaving work to avoid Missing Checkout.',
        'TRUE_FALSE',
        'True',
        'False',
        '',
        '',
        'A',
        1,
        'Unclosed shifts auto-close at midnight and are flagged as Missing Checkout.',
    ],
    [
        'Which channel should be used for official team-wide policy announcements in Vaani?',
        'MCQ',
        'Personal SMS',
        'Vaani Notices',
        'Call logs',
        'None of the above',
        'B',
        2,
        'Vaani Notices delivers tracked announcements with push alerts.',
    ],
]


def build_xlsx_template() -> bytes:
    """Generates a styled Excel (.xlsx) quiz import template with sample MCQ & True/False rows."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Questions'

    header_fill = PatternFill(start_color='4F46E5', end_color='4F46E5', fill_type='solid')
    header_font = Font(bold=True, color='FFFFFF', size=11)
    ws.append(TEMPLATE_COLUMNS)
    for col_idx in range(1, len(TEMPLATE_COLUMNS) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

    for row in SAMPLE_ROWS:
        ws.append(row)

    widths = [48, 14, 24, 24, 24, 24, 16, 10, 40]
    for idx, width in enumerate(widths, start=1):
        col_letter = openpyxl.utils.get_column_letter(idx)
        ws.column_dimensions[col_letter].width = width
    ws.freeze_panes = 'A2'

    # Guide sheet
    guide = wb.create_sheet('Instructions')
    guide.append(['Column', 'Required?', 'Allowed Values / Notes'])
    guide.append(['Question', 'Yes', 'The full question text shown to the employee.'])
    guide.append(['Type', 'Optional (default MCQ)', 'MCQ (4 options) or TRUE_FALSE (2 options: True / False).'])
    guide.append(['Option A / Option B', 'Yes', 'For TRUE_FALSE, leave blank to auto-fill True / False.'])
    guide.append(['Option C / Option D', 'Optional for MCQ', 'Leave blank for TRUE_FALSE questions.'])
    guide.append(['Correct Answer', 'Yes', 'A, B, C, or D (or True / False for TRUE_FALSE, or exact option text).'])
    guide.append(['Points', 'Optional (default 1)', 'Positive integer score weight for this question.'])
    guide.append(['Explanation', 'Optional', 'Shown after submission if Admin enables Reveal Answers.'])
    guide.column_dimensions['A'].width = 22
    guide.column_dimensions['B'].width = 24
    guide.column_dimensions['C'].width = 64

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_csv_template() -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(TEMPLATE_COLUMNS)
    for row in SAMPLE_ROWS:
        writer.writerow(row)
    return buf.getvalue().encode('utf-8-sig')


def _normalize_header(raw) -> str:
    key = ' '.join(str(raw or '').strip().lower().replace('-', ' ').split())
    return HEADER_ALIASES.get(key, '')


def _parse_rows_from_file(uploaded_file) -> Tuple[List[Dict[str, str]], List[str]]:
    name = (getattr(uploaded_file, 'name', '') or '').lower()
    raw_bytes = uploaded_file.read()
    if not raw_bytes:
        return [], ['Uploaded file is empty.']

    if name.endswith('.xlsx') or name.endswith('.xlsm'):
        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
            ws = wb.active
            raw_rows = list(ws.iter_rows(values_only=True))
            wb.close()
        except Exception as exc:
            return [], [f'Could not read Excel workbook: {exc}']
    elif name.endswith('.csv') or name.endswith('.txt'):
        try:
            text = raw_bytes.decode('utf-8-sig')
        except UnicodeDecodeError:
            text = raw_bytes.decode('latin-1', errors='replace')
        reader = csv.reader(io.StringIO(text))
        raw_rows = list(reader)
    else:
        return [], ['Unsupported file format. Please upload an Excel (.xlsx) or CSV (.csv) file.']

    if not raw_rows:
        return [], ['No rows found in the uploaded file.']

    header_row = raw_rows[0]
    col_map: Dict[int, str] = {}
    for idx, cell in enumerate(header_row):
        mapped = _normalize_header(cell)
        if mapped:
            col_map[idx] = mapped

    if 'question_text' not in col_map.values() or 'correct_option' not in col_map.values():
        return [], [
            'Missing required headers. Expected at least "Question", "Option A", "Option B", and "Correct Answer". Download our template for exact columns.'
        ]

    dict_rows: List[Dict[str, str]] = []
    for row_num, values in enumerate(raw_rows[1:], start=2):
        if not values or all(str(v or '').strip() == '' for v in values):
            continue
        item = {'_row': str(row_num)}
        for idx, field_name in col_map.items():
            val = values[idx] if idx < len(values) else ''
            item[field_name] = '' if val is None else str(val).strip()
        dict_rows.append(item)

    if not dict_rows:
        return [], ['No question rows were found below the header row.']

    return dict_rows, []


def parse_quiz_questions_file(uploaded_file) -> Tuple[List[Dict], List[str]]:
    """Parses and validates an uploaded .xlsx or .csv file into normalized question dicts."""
    dict_rows, parse_errors = _parse_rows_from_file(uploaded_file)
    if parse_errors:
        return [], parse_errors

    parsed: List[Dict] = []
    errors: List[str] = []

    for row in dict_rows:
        row_num = row.get('_row', '?')
        q_text = (row.get('question_text') or '').strip()
        if not q_text:
            errors.append(f'Row {row_num}: Question text is required.')
            continue

        raw_type = (row.get('question_type') or 'MCQ').strip().upper().replace(' ', '_').replace('/', '_')
        if raw_type in {'TF', 'TRUE_FALSE', 'TRUEFALSE', 'BOOLEAN', 'YES_NO'}:
            q_type = 'TRUE_FALSE'
        else:
            q_type = 'MCQ'

        opt_a = (row.get('option_a') or '').strip()
        opt_b = (row.get('option_b') or '').strip()
        opt_c = (row.get('option_c') or '').strip()
        opt_d = (row.get('option_d') or '').strip()

        if q_type == 'TRUE_FALSE':
            opt_a = opt_a or 'True'
            opt_b = opt_b or 'False'
            opt_c = ''
            opt_d = ''

        if not opt_a or not opt_b:
            errors.append(f'Row {row_num}: Both Option A and Option B are required.')
            continue

        raw_ans = (row.get('correct_option') or '').strip()
        norm_ans = raw_ans.upper()
        if norm_ans in {'OPTION A', 'OPT A', '1'}:
            norm_ans = 'A'
        elif norm_ans in {'OPTION B', 'OPT B', '2'}:
            norm_ans = 'B'
        elif norm_ans in {'OPTION C', 'OPT C', '3'}:
            norm_ans = 'C'
        elif norm_ans in {'OPTION D', 'OPT D', '4'}:
            norm_ans = 'D'
        elif q_type == 'TRUE_FALSE' and norm_ans in {'TRUE', 'T', 'YES'}:
            norm_ans = 'A'
        elif q_type == 'TRUE_FALSE' and norm_ans in {'FALSE', 'F', 'NO'}:
            norm_ans = 'B'
        elif norm_ans not in {'A', 'B', 'C', 'D'}:
            # Try matching exact option text (case-insensitive)
            lower_ans = raw_ans.lower()
            matched = ''
            for k, text_val in (('A', opt_a), ('B', opt_b), ('C', opt_c), ('D', opt_d)):
                if text_val and text_val.lower() == lower_ans:
                    matched = k
                    break
            norm_ans = matched

        valid_keys = {'A', 'B'}
        if q_type == 'MCQ':
            if opt_c:
                valid_keys.add('C')
            if opt_d:
                valid_keys.add('D')

        if norm_ans not in valid_keys:
            errors.append(
                f'Row {row_num}: Correct Answer "{raw_ans}" does not match a valid populated option ({", ".join(sorted(valid_keys))}).'
            )
            continue

        raw_pts = (row.get('points') or '1').strip()
        try:
            pts = int(float(raw_pts)) if raw_pts else 1
            if pts < 1 or pts > 100:
                pts = 1
        except ValueError:
            pts = 1

        parsed.append({
            'question_type': q_type,
            'question_text': q_text,
            'option_a': opt_a[:500],
            'option_b': opt_b[:500],
            'option_c': opt_c[:500],
            'option_d': opt_d[:500],
            'correct_option': norm_ans,
            'points': pts,
            'explanation': (row.get('explanation') or '').strip(),
        })

    return parsed, errors
