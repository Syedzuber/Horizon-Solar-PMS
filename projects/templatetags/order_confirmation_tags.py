"""
OCF-B1 (Q7) — the "Order Confirmation form" link on that task's row.

A TAG AND NOT A CONTEXT FLAG, because _task_row.html is also drawn by the HTMX responders:
a flag set by project_overview would be missing after the first status change and the link
would vanish (the duplicate_tags precedent). The tag travels with the row.

NO RULE HERE. order_confirmation.form_is_open_to() decides who sees the link, the same call
the project page's button makes, and the page itself checks again.

NO QUERY FOR ANOTHER TASK'S ROW. The task is known by its template code, never its name (it
can be renamed). The page and the phase responders join template_task. The one-row
responders do not, so there the code is read only for a row whose role is BD, which in the
Residential template is this task alone.
"""
from django import template

from ..models import Task
from ..order_confirmation import OCR_TASK_CODE, form_is_open_to, order_confirmation_live

register = template.Library()


@register.simple_tag(takes_context=True)
def order_confirmation_link(context, task):
    """{% order_confirmation_link task as show %}: True on the Order Confirmation task's row
    for someone who may open the form. Reads `project`, `request` and `is_assigned_pm` from
    the row's context. The switch is asked first, so with it off nothing else is read."""
    if not order_confirmation_live() or not task or not task.template_task_id:
        return False
    if not Task.template_task.is_cached(task) and task.assigned_role != Task.BD:
        return False
    if task.template_task.code != OCR_TASK_CODE:
        return False
    # Who may open the form; anyone else is not told that it exists.
    return form_is_open_to(context['request'].user, context['project'],
                           can_manage=context.get('is_assigned_pm'))
