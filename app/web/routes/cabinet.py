"""Личный кабинет получателя данных (п. 4.2 ТЗ, ARCHITECTURE 6.1, раздел 11, п. 3).

Только завершённые стоянки платных зон, фильтр периода по дате въезда; итоги — по всему периоду, а не по странице.
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy import case, func, select

from core.db import get_settings, session
from core.models import User, ZoneVisit, in_paid_zone
from web.auth import require
from web.pagination import page_number, paginate
from web.routes.journal import Filters, ordered, zone_names
from web.templating import render

router = APIRouter()


@router.get("/cabinet")
def cabinet(request: Request, page: str | None = None, user: User = Depends(require("admin", "recipient"))):
    params = request.query_params
    filters = Filters.parse(None, params.get("from"), params.get("to"))  # в кабинете только период
    with session() as s:
        tz = get_settings(s)["timezone"]
        query = filters.apply(select(ZoneVisit).where(ZoneVisit.status == "closed", in_paid_zone()), tz)
        result = paginate(s, ordered(query), page_number(page))
        totals = query.order_by(None).subquery()
        amount, count, free = s.execute(select(
            func.coalesce(func.sum(totals.c.amount), 0),
            func.count(),
            func.coalesce(func.sum(case((totals.c.amount == 0, 1), else_=0)), 0),
        ).select_from(totals)).one()
        zones = zone_names(s)
    qs = filters.query_string()
    context = {
        "page": result,
        "zones": zones,
        "filters": filters,
        "total_amount": amount,
        "count": count,
        "free_count": free,
        "base": f"/cabinet?{qs}" if qs else "/cabinet",
    }
    headers = {"Vary": "HX-Request"}
    if request.headers.get("HX-Request") and not request.headers.get("HX-History-Restore-Request"):
        headers["HX-Push-Url"] = context["base"]
        return render(request, "_cabinet_results.html", context, headers=headers)
    return render(request, "cabinet.html", context, headers=headers)
