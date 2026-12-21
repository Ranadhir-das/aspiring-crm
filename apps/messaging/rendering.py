import html
import re
import urllib.parse
from django.utils import timezone
from .models import extract_youtube_id


TEMPLATE_VARIABLES = [
    ('student_name', 'Lead / student full name'),
    ('phone', 'Lead phone number'),
    ('email', 'Lead email address'),
    ('course', 'Preferred course (MBBS, MBA, etc.)'),
    ('service', 'Assigned CRM service'),
    ('location', 'Lead city / location'),
    ('college', 'College / institution'),
    ('neet_status', 'NEET qualification status'),
    ('intake', 'Preferred admission intake'),
    ('caller_name', 'Assigned caller / sender name'),
    ('caller_phone', 'Sender phone number'),
    ('ai_score', 'Lead AI score (0-100)'),
    ('lead_temp', 'Lead temperature (Hot/Warm/etc.)'),
    ('video_url', 'Attached video link'),
    ('cta_url', 'Action button link'),
]


def build_lead_context(lead=None, user=None, extra: dict | None = None) -> dict:
    ctx = {
        'student_name': 'there',
        'name': 'there',
        'phone': '',
        'email': '',
        'course': 'your course',
        'service': '',
        'location': '',
        'college': '',
        'neet_status': '',
        'intake': '',
        'caller_name': 'Vaani Admissions Team',
        'caller_phone': '',
        'ai_score': '',
        'lead_temp': '',
        'video_url': '',
        'cta_url': '',
        'year': str(timezone.localdate().year),
    }
    if lead is not None:
        lead_name = (getattr(lead, 'name', '') or '').strip() or 'there'
        course_label = ''
        try:
            course_label = (lead.preferred_course_label or '').strip()
        except Exception:
            course_label = ''
        service_label = ''
        if getattr(lead, 'service_type_id', None) and getattr(lead, 'service_type', None):
            service_label = lead.service_type.name
        elif getattr(lead, 'service', ''):
            service_label = lead.service
        ctx.update({
            'student_name': lead_name,
            'name': lead_name,
            'phone': getattr(lead, 'phone', '') or '',
            'email': getattr(lead, 'email', '') or '',
            'course': course_label or service_label or 'your admission',
            'service': service_label or course_label,
            'location': getattr(lead, 'location', '') or '',
            'college': getattr(lead, 'college', '') or '',
            'neet_status': getattr(lead, 'neet_status', '') or '',
            'intake': getattr(lead, 'preferred_intake', '') or '',
            'ai_score': str(getattr(lead, 'ai_score', '') or ''),
            'lead_temp': getattr(lead, 'get_ai_temperature_display', lambda: '')(),
        })
        caller = getattr(lead, 'assigned_caller', None)
        if caller is not None:
            ctx['caller_name'] = (caller.get_full_name() or caller.username or '').strip() or ctx['caller_name']
            ctx['caller_phone'] = getattr(caller, 'phone', '') or ''
    if user is not None and getattr(user, 'is_authenticated', False):
        sender = (user.get_full_name() or user.username or '').strip()
        if sender:
            ctx['caller_name'] = sender
        if getattr(user, 'phone', ''):
            ctx['caller_phone'] = user.phone
    if extra:
        for k, v in extra.items():
            if v is not None:
                ctx[str(k)] = str(v)
    return ctx


def render_message_text(template_str: str, context: dict) -> str:
    """Safe placeholder replacement for {{var}} and {var} — never evaluates Python expressions."""
    if not template_str:
        return ''
    return re.sub(
        r'\{\{\s*(\w+)\s*\}\}|\{(\w+)\}',
        lambda m: str(context.get(m.group(1) or m.group(2), m.group(0))),
        template_str,
    )


def sign_click_url(tracking_token, destination_url: str) -> str:
    """Compute a compact HMAC-SHA256 signature binding tracking_token + destination_url."""
    import hashlib
    import hmac
    from django.conf import settings
    secret = (getattr(settings, 'SECRET_KEY', '') or 'vaani').encode('utf-8')
    payload = f"{tracking_token}|{(destination_url or '').strip()}".encode('utf-8')
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()[:32]


def verify_click_url_signature(tracking_token, destination_url: str, sig: str) -> bool:
    import hmac
    if not sig or not tracking_token or not destination_url:
        return False
    expected = sign_click_url(tracking_token, destination_url)
    return hmac.compare_digest(expected, str(sig).strip())


def build_tracked_click_url(base_url: str, tracking_token, destination_url: str) -> str:
    dest = (destination_url or '').strip()
    if not dest or not dest.lower().startswith(('http://', 'https://')):
        return dest
    root = (base_url or '').rstrip('/')
    if not root or not tracking_token:
        return dest
    sig = sign_click_url(tracking_token, dest)
    qs = urllib.parse.urlencode({'u': dest, 'sig': sig})
    return f'{root}/m/c/{tracking_token}/?{qs}'


def build_branded_email_html(
    *,
    subject: str,
    body_text: str,
    body_html: str = '',
    brand_name: str = 'Vaani Admissions',
    image_url: str = '',
    video_url: str = '',
    cta_label: str = '',
    cta_url: str = '',
    tracking_token=None,
    base_url: str = '',
    include_tracking: bool = True,
) -> str:
    """Renders an email-client-safe responsive HTML email with image banner, video thumbnail card, CTA, pixel & unsubscribe."""
    root = (base_url or '').rstrip('/')
    safe_brand = html.escape(brand_name or 'Vaani CRM')
    safe_subject = html.escape(subject or brand_name)

    # Convert plain body text to clean HTML paragraphs when custom HTML isn't provided
    if body_html and body_html.strip():
        inner_body = body_html.strip()
    else:
        paragraphs = [p.strip() for p in re.split(r'\n{2,}', (body_text or '').strip()) if p.strip()]
        if not paragraphs:
            paragraphs = ['']
        inner_body = ''.join(
            f'<p style="margin:0 0 14px;font-size:15px;line-height:1.65;color:#1e293b;">'
            f'{html.escape(p).replace(chr(10), "<br>")}</p>'
            for p in paragraphs
        )

    hero_img_block = ''
    if image_url and image_url.lower().startswith(('http://', 'https://')):
        safe_img = html.escape(image_url)
        hero_img_block = (
            f'<tr><td style="padding:0 28px 20px;">'
            f'<img src="{safe_img}" alt="{safe_subject}" '
            f'style="display:block;width:100%;max-width:544px;height:auto;border-radius:12px;border:1px solid #e2e8f0;">'
            f'</td></tr>'
        )

    video_block = ''
    if video_url and video_url.lower().startswith(('http://', 'https://')):
        tracked_video = (
            build_tracked_click_url(root, tracking_token, video_url)
            if include_tracking and root and tracking_token else video_url
        )
        safe_vurl = html.escape(tracked_video)
        yt_id = extract_youtube_id(video_url)
        thumb = f'https://img.youtube.com/vi/{yt_id}/hqdefault.jpg' if yt_id else ''
        if thumb:
            video_block = (
                f'<tr><td style="padding:4px 28px 20px;">'
                f'<a href="{safe_vurl}" target="_blank" rel="noopener" style="display:block;text-decoration:none;border-radius:12px;overflow:hidden;border:1px solid #cbd5e1;background:#0f172a;">'
                f'<img src="{html.escape(thumb)}" alt="Watch Video" style="display:block;width:100%;max-width:544px;height:auto;">'
                f'<div style="padding:12px 16px;background:#1e1b4b;color:#ffffff;font-family:Arial,sans-serif;font-size:14px;font-weight:700;">'
                f'▶ Watch Video Presentation &rarr;</div></a></td></tr>'
            )
        else:
            video_block = (
                f'<tr><td style="padding:4px 28px 20px;">'
                f'<a href="{safe_vurl}" target="_blank" rel="noopener" '
                f'style="display:block;padding:16px 20px;border-radius:12px;background:#eef2ff;border:1px solid #c7d2fe;color:#312e81;text-decoration:none;font-weight:700;font-size:14px;">'
                f'▶ Watch Video Link &rarr;</a></td></tr>'
            )

    cta_block = ''
    if cta_url and cta_url.lower().startswith(('http://', 'https://')):
        tracked_cta = (
            build_tracked_click_url(root, tracking_token, cta_url)
            if include_tracking and root and tracking_token else cta_url
        )
        label = html.escape(cta_label or 'Learn More')
        cta_block = (
            f'<tr><td style="padding:6px 28px 24px;">'
            f'<a href="{html.escape(tracked_cta)}" target="_blank" rel="noopener" '
            f'style="display:inline-block;padding:13px 26px;border-radius:10px;background:#4f46e5;color:#ffffff;text-decoration:none;font-family:Arial,sans-serif;font-size:14px;font-weight:700;">'
            f'{label}</a></td></tr>'
        )

    unsub_html = ''
    pixel_html = ''
    if include_tracking and root and tracking_token:
        unsub_url = html.escape(f'{root}/m/unsubscribe/{tracking_token}/')
        unsub_html = (
            f' · <a href="{unsub_url}" style="color:#64748b;text-decoration:underline;">Unsubscribe</a>'
        )
        pixel_url = html.escape(f'{root}/m/o/{tracking_token}.gif')
        pixel_html = f'<img src="{pixel_url}" width="1" height="1" alt="" style="display:block;border:0;width:1px;height:1px;">'

    return f'''<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{safe_subject}</title></head>
<body style="margin:0;padding:0;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f1f5f9;padding:28px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:600px;background:#ffffff;border-radius:16px;overflow:hidden;border:1px solid #e2e8f0;box-shadow:0 8px 24px rgba(15,23,42,0.06);">
          <tr>
            <td style="padding:20px 28px;background:linear-gradient(135deg,#4f46e5,#7c3aed);color:#ffffff;">
              <div style="font-size:11px;font-weight:700;letter-spacing:1.4px;text-transform:uppercase;opacity:0.85;">{safe_brand}</div>
              <h1 style="margin:6px 0 0;font-size:20px;line-height:1.3;font-weight:800;color:#ffffff;">{safe_subject}</h1>
            </td>
          </tr>
          <tr>
            <td style="padding:24px 28px 12px;">
              {inner_body}
            </td>
          </tr>
          {hero_img_block}
          {video_block}
          {cta_block}
          <tr>
            <td style="padding:18px 28px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:12px;line-height:1.5;color:#64748b;">
              Sent by <strong>{safe_brand}</strong>{unsub_html}
            </td>
          </tr>
        </table>
        {pixel_html}
      </td>
    </tr>
  </table>
</body>
</html>'''
