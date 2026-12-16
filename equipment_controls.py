"""Individual calendar-based controls, with no implicit migration of earlier records."""
from calendar import monthrange
from datetime import date, timedelta
from .equipment_models import EquipmentControl


def next_control_due(day, value, unit):
    if unit == 'days':
        return day + timedelta(days=value)
    if unit != 'months':
        raise ValueError('Unidade de periodicidade inválida')
    year, month0 = divmod(day.year * 12 + day.month - 1 + value, 12)
    month = month0 + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def control_rows(db, eq, events, today=None):
    today = today or date.today()
    plans = db.query(EquipmentControl).filter_by(org_id=eq.org_id,equipment_id=eq.id).order_by(EquipmentControl.id).all()
    rows = []
    for p in plans:
        history = [e for e in events if getattr(e,'control_id',None)==p.id and not getattr(e,'annulled',False)]
        last = max(history,key=lambda e:(e.performed_on,e.id),default=None)
        due = next_control_due(last.performed_on,p.interval_value,p.interval_unit) if last else p.first_due
        # After a failure, it remains a nonconforming control, not a renewed validity.
        if last and last.outcome != 'pass':
            due = min(due, last.performed_on)
        days = (due-today).days
        state = ('retired' if p.retired_at else 'failed' if last and last.outcome!='pass'
                 else 'overdue' if days<0 else 'initial' if not last else 'current')
        rows.append(dict(plan=p,last=last,due=due,days=days,state=state,
                         valid=bool(last and last.outcome=='pass' and days>=0 and not p.retired_at)))
    return rows


def legacy_covered(controls, kind):
    return any(not r['plan'].retired_at and r['plan'].mandatory and r['plan'].replaces_legacy
               and r['plan'].kind==kind for r in controls)


def control_blockers(controls):
    out=[]
    for r in controls:
        p=r['plan']
        if p.retired_at:continue
        if (p.mandatory and not r['valid']) or r['state']=='failed':
            reason={'failed':'resultado não satisfatório','overdue':'prazo vencido','initial':'sem execução satisfatória inicial'}.get(r['state'],'controle sem resultado válido')
            out.append(f'Controle individual — {p.title}: {reason}')
    return out
