import csv
from decimal import Decimal
from uuid import uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import HttpResponseBadRequest, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views import View
from django.views.generic import CreateView, FormView, ListView, TemplateView, UpdateView

from apps.users.models import worker_role_choices
from apps.users.permissions import (
    ApprovedUserRequiredMixin,
    StockTakerRequiredMixin,
    WarehouseAdminRequiredMixin,
)

from . import notifications, selectors, services
from .forms import (
    ExpenseFilterForm,
    ExpenseForm,
    KirimForm,
    MaterialForm,
    OffcutForm,
    PdfDateRangeForm,
    ReportFilterForm,
    WithdrawOffcutForm,
    WithdrawWholeForm,
)
from .models import (
    BaseMaterial,
    Category,
    InventoryTransaction,
    LeftoverOffcut,
    MeasurementUnit,
    category_choices,
    category_codes,
    default_roles_for_category,
    expense_category_label,
    offcut_category_codes,
    transaction_type_label,
    unit_short_label,
)
from .pdf_export import format_period_label, pdf_response, render_pdf_table
from .templatetags.wms import month_name, qty, usd


def apply_service_errors(form, exc: ValidationError) -> None:
    """Attach a service-layer ValidationError to the matching form fields."""
    if hasattr(exc, "error_dict"):
        for field, errors in exc.error_dict.items():
            target = field if field in form.fields else None
            for error in errors:
                form.add_error(target, error)
    else:
        for message in exc.messages:
            form.add_error(None, message)


def fmt_qty(value: Decimal) -> str:
    return f"{Decimal(value).normalize():f}"


def group_by_dimensions(rows, dimension_categories, *, material_for_row):
    groups = {True: [], False: []}
    for row in rows:
        groups[material_for_row(row).category in dimension_categories].append(row)
    return [(has_dimensions, items) for has_dimensions, items in groups.items() if items]


# ---------------------------------------------------------------------------
# Worker-facing inventory
# ---------------------------------------------------------------------------
class HomeView(ApprovedUserRequiredMixin, TemplateView):
    """Tabbed inventory: whole materials (top) and leftover offcuts (bottom)."""

    template_name = "inventory/home.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        query = self.request.GET.get("q", "").strip()
        category = self.request.GET.get("category", "")
        if category not in category_codes():
            category = ""
        tab = self.request.GET.get("tab", "whole")

        exact = self.request.GET.get("match") == "exact"
        filters = {"query": query, "category": category, "exact": exact}
        whole = selectors.search_stock(selectors.visible_whole_stock(user), **filters)
        offcuts = selectors.search_stock(selectors.visible_offcuts(user), **filters)
        visible_categories = set(selectors.visible_materials(user).values_list("category", flat=True).distinct())
        dimension_categories = offcut_category_codes()
        whole_page = Paginator(whole.order_by("material__category", "material__name", "pk"), 50).get_page(
            self.request.GET.get("whole_page")
        )
        offcut_page = Paginator(offcuts.order_by("-created_at", "-pk"), 50).get_page(
            self.request.GET.get("offcut_page")
        )

        context.update(
            {
                "whole_stock": whole_page.object_list,
                "offcuts": offcut_page.object_list,
                "whole_page": whole_page,
                "offcut_page": offcut_page,
                "query": query,
                "exact_search": exact,
                "category": category,
                "dimension_categories": dimension_categories,
                "whole_groups": group_by_dimensions(
                    whole_page.object_list, dimension_categories, material_for_row=lambda stock: stock.material
                ),
                "show_offcuts": True,
                "tab": "offcuts" if tab == "offcuts" else "whole",
                "categories": [(code, name) for code, name in category_choices() if code in visible_categories],
                "can_add_offcut": selectors.offcut_capable_materials(user).exists(),
            }
        )
        return context


class MaterialSuggestionsView(ApprovedUserRequiredMixin, View):
    def get(self, request):
        query = request.GET.get("q", "").strip()
        category = request.GET.get("category", "")
        names = []
        if query and len(query) <= BaseMaterial._meta.get_field("name").max_length:
            materials = selectors.visible_materials(request.user)
            if category:
                materials = materials.filter(category=category)
            # Names that start with what was typed come first, then names that contain it elsewhere.
            names = list(materials.filter(name__istartswith=query).order_by("name").values_list("name", flat=True)[:8])
            if len(names) < 8:
                more = materials.filter(selectors.text_search_q("name", query)).exclude(name__in=names)
                names += list(more.order_by("name").values_list("name", flat=True)[: 8 - len(names)])
        return JsonResponse({"names": names}, headers={"Cache-Control": "private, no-store"})


class WithdrawWholeView(StockTakerRequiredMixin, FormView):
    """'Oldim' — worker takes whole units off the shelf."""

    form_class = WithdrawWholeForm
    template_name = "inventory/withdraw_whole.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            self.stock = get_object_or_404(selectors.visible_whole_stock(request.user), pk=kwargs["pk"])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "stock": self.stock}

    def get_context_data(self, **kwargs):
        return super().get_context_data(stock=self.stock, **kwargs)

    def form_valid(self, form):
        try:
            entry = services.withdraw_whole_material(
                material=self.stock.material,
                user=self.request.user,
                quantity=form.cleaned_data["quantity"],
                notes=form.cleaned_data.get("notes", ""),
            )
        except ValidationError as exc:
            apply_service_errors(form, exc)
            self.stock.refresh_from_db()
            return self.form_invalid(form)
        unit = self.stock.material.unit_short
        messages.success(
            self.request,
            _("Chiqim yozildi: %(name)s — %(amount)s %(unit)s. Omborda qoldi: %(left)s %(unit)s.") % {
                "name": self.stock.material.name,
                "amount": fmt_qty(entry.quantity_abs),
                "left": fmt_qty(entry.stock_after),
                "unit": unit,
            },
        )
        return redirect(reverse("inventory:home") + "?tab=whole")


class OffcutCreateView(ApprovedUserRequiredMixin, FormView):
    """'Qoldiq qo'shish' — log a reusable leftover piece."""

    form_class = OffcutForm
    template_name = "inventory/offcut_form.html"

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "user": self.request.user}

    def get_initial(self):
        initial = super().get_initial()
        material_id = self.request.GET.get("material")
        if material_id and material_id.isdigit():
            initial["material"] = int(material_id)
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["form"]
        context["sheet_sizes"] = {
            str(m.pk): [m.whole_stock.length_mm, m.whole_stock.width_mm]
            for m in form.fields["material"].queryset
            if hasattr(m, "whole_stock") and m.whole_stock.length_mm
        }
        context["measured_materials"] = [
            m.pk for m in form.fields["material"].queryset if m.category in offcut_category_codes()
        ]
        context["recent_offcuts"] = selectors.visible_offcuts(self.request.user).order_by("-created_at")[:10]
        return context

    def form_valid(self, form):
        data = form.cleaned_data
        try:
            offcut = services.register_offcut(
                material=data["material"],
                user=self.request.user,
                length_mm=data["length_mm"],
                width_mm=data["width_mm"],
                quantity=data["quantity"],
                notes=data.get("notes", ""),
            )
        except ValidationError as exc:
            apply_service_errors(form, exc)
            return self.form_invalid(form)
        if offcut.has_dimensions:
            text = _("Qoldiq qo'shildi: %(name)s %(length)s×%(width)s mm — %(count)s dona.") % {
                "name": offcut.material.name,
                "length": offcut.length_mm,
                "width": offcut.width_mm,
                "count": offcut.quantity,
            }
        else:
            text = _("Qoldiq qo'shildi: %(name)s — %(count)s dona.") % {
                "name": offcut.material.name,
                "count": offcut.quantity,
            }
        messages.success(self.request, text)
        return redirect(reverse("inventory:home") + "?tab=offcuts")


class OffcutWithdrawView(StockTakerRequiredMixin, FormView):
    form_class = WithdrawOffcutForm
    template_name = "inventory/withdraw_offcut.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            self.offcut = get_object_or_404(selectors.visible_offcuts(request.user), pk=kwargs["pk"])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        return {**super().get_form_kwargs(), "max_quantity": self.offcut.quantity}

    def get_context_data(self, **kwargs):
        return super().get_context_data(offcut=self.offcut, **kwargs)

    def form_valid(self, form):
        try:
            services.withdraw_offcut(
                offcut=self.offcut,
                user=self.request.user,
                quantity=form.cleaned_data["quantity"],
                notes=form.cleaned_data.get("notes", ""),
            )
        except ValidationError as exc:
            apply_service_errors(form, exc)
            return self.form_invalid(form)
        messages.success(
            self.request,
            _("Qoldiq olindi: %(name)s %(length)s×%(width)s mm — %(count)s dona.") % {
                "name": self.offcut.material.name,
                "length": self.offcut.length_mm,
                "width": self.offcut.width_mm,
                "count": form.cleaned_data["quantity"],
            },
        )
        return redirect(reverse("inventory:home") + "?tab=offcuts")


class MyHistoryView(ApprovedUserRequiredMixin, ListView):
    """Admins see everyone's ledger; other workers see only their own entries."""

    template_name = "inventory/my_history.html"
    context_object_name = "transactions"
    paginate_by = 30

    def get_queryset(self):
        qs = InventoryTransaction.objects.select_related("material", "user", "reversal")
        if not self.request.user.is_warehouse_admin:
            qs = qs.filter(user=self.request.user)
        return qs


class ReverseTransactionView(WarehouseAdminRequiredMixin, View):
    def get(self, request, pk):
        entry = get_object_or_404(InventoryTransaction.objects.select_related("material"), pk=pk)
        return TemplateResponse(request, "inventory/reverse_transaction.html", {"entry": entry})

    def post(self, request, pk):
        entry = get_object_or_404(InventoryTransaction, pk=pk)
        try:
            services.reverse_transaction(entry=entry, user=request.user)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, _("Harakat qaytarildi."))
        return redirect("inventory:my_history")


# ---------------------------------------------------------------------------
# Admin dashboard
# ---------------------------------------------------------------------------
class DashboardView(WarehouseAdminRequiredMixin, TemplateView):
    template_name = "inventory/dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.localdate()
        flows = selectors.recent_month_flows(6, today=today)
        current = flows[-1]
        previous = flows[-2] if len(flows) > 1 else None
        peak = max([max(f.kirim_usd, f.chiqim_usd) for f in flows] + [Decimal("0")])
        context.update(
            {
                "valuation_usd": selectors.warehouse_valuation_usd(),
                "current_flow": current,
                "previous_flow": previous,
                "month_flows": flows,
                "flow_peak": peak,
                "flow_chart": {
                    "labels": [month_name(f.month).capitalize() for f in flows],
                    "up": [float(f.kirim_usd) for f in flows],
                    "down": [float(f.chiqim_usd) for f in flows],
                },
                "low_stock": selectors.low_stock_items(),
                "recent_transactions": selectors.filter_transactions()[:5],
                "material_count": BaseMaterial.objects.filter(is_active=True).count(),
                "offcut_count": LeftoverOffcut.objects.filter(material__is_active=True).count(),
                "offcut_value_usd": selectors.estimated_offcut_value_usd(),
                "month_expenses": selectors.monthly_expense_totals(today.year, today.month),
            }
        )
        return context


class MaterialListView(WarehouseAdminRequiredMixin, ListView):
    template_name = "inventory/material_list.html"
    context_object_name = "materials"
    paginate_by = 50

    def get_queryset(self):
        qs = BaseMaterial.objects.select_related("whole_stock").order_by("-is_active", "category", "name")
        query = self.request.GET.get("q", "").strip()
        category = self.request.GET.get("category", "")
        status = self.request.GET.get("status", "active")
        if query:
            qs = qs.filter(selectors.text_search_q("name", query))
        if category in category_codes():
            qs = qs.filter(category=category)
        if status == "active":
            qs = qs.filter(is_active=True)
        elif status == "archived":
            qs = qs.filter(is_active=False)
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        category = self.request.GET.get("category", "")
        dimension_categories = offcut_category_codes()
        context.update(
            {
                "query": self.request.GET.get("q", ""),
                "category": category,
                "status": self.request.GET.get("status", "active"),
                "categories": category_choices(),
                "dimension_categories": dimension_categories,
                "show_dimensions": category in dimension_categories or category not in category_codes(),
            }
        )
        return context


DEFAULT_CATEGORY_UNITS = {
    "HARDWARE": MeasurementUnit.PIECE.value,
    "UPAKOVKA": MeasurementUnit.PIECE.value,
    "KRASKA": MeasurementUnit.LITER.value,
    "GRUNTOFKA": MeasurementUnit.LITER.value,
    "LIQUID": MeasurementUnit.LITER.value,
    "LMDF": MeasurementUnit.PIECE.value,
    "LDSP": MeasurementUnit.PIECE.value,
    "FANER": MeasurementUnit.PIECE.value,
    "DSP": MeasurementUnit.PIECE.value,
    "SHEET": MeasurementUnit.PIECE.value,
    "PVC": MeasurementUnit.METER.value,
    "LINEAR": MeasurementUnit.METER.value,
}


def material_name_examples():
    return {
        "LMDF": [_('LMDF oq mat 18 mm'), _('LMDF eman 16 mm')],
        "LDSP": [_('LDSP oq 16 mm'), _('LDSP yong‘oq 18 mm')],
        "FANER": [_('Qayin faner 12 mm'), _('Faner 18 mm')],
        "DSP": [_('DSP 16 mm'), _('DSP 22 mm')],
        "KRASKA": [_('Lak mat'), _('Kraska oq mat'), _('Akril kraska oq')],
        "GRUNTOFKA": [_('Oq gruntovka'), _('Yog‘och uchun gruntovka')],
        "PVC": [_('PVC oq 22 × 1 mm'), _('PVC eman 22 × 2 mm')],
        "HARDWARE": [_('Samarez 4 × 16 mm'), _('Petlya 35 mm')],
        "UPAKOVKA": [_('Qadoqlash plyonkasi'), _('Karton burchak')],
    }


class MaterialFormContextMixin:
    """Shared smart-grid context for MaterialCreateView and MaterialUpdateView."""

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context["form"]
        cats = list(Category.objects.all())
        context["offcut_categories"] = sorted(offcut_category_codes())
        context["worker_roles_meta"] = [
            {"code": str(code), "label": str(label).split(" (")[0]}
            for code, label in worker_role_choices()
        ]
        context["unit_labels_meta"] = {
            unit.value: str(unit_short_label(unit.value))
            for unit in MeasurementUnit
        }
        context["category_defaults"] = {
            cat.code: {
                "roles": default_roles_for_category(cat.code),
                "offcut": bool(cat.supports_offcuts),
                "unit": DEFAULT_CATEGORY_UNITS.get(cat.code, ""),
            }
            for cat in cats
        }
        active_codes = {cat.code for cat in cats if cat.is_active}
        context["material_name_examples"] = {
            code: names for code, names in material_name_examples().items() if code in active_codes
        }
        context["initial_roles"] = [str(r) for r in (form["allowed_roles"].value() or [])]
        recent_materials = BaseMaterial.objects.select_related("whole_stock").order_by("-created_at", "-id")[:12]
        context["recent_material_groups"] = group_by_dimensions(
            recent_materials, context["offcut_categories"], material_for_row=lambda material: material
        )
        return context


class MaterialCreateView(WarehouseAdminRequiredMixin, MaterialFormContextMixin, CreateView):
    form_class = MaterialForm
    template_name = "inventory/material_form.html"

    def form_valid(self, form):
        data = form.cleaned_data
        try:
            with transaction.atomic():
                form.create_pending_category()
                material = services.create_material(
                    name=data["name"],
                    category=data["category"],
                    unit_of_measure=data["unit_of_measure"],
                    allowed_roles=data.get("allowed_roles"),
                    minimum_threshold=data.get("minimum_threshold") or Decimal("0"),
                    length_mm=data.get("length_mm"),
                    width_mm=data.get("width_mm"),
                )
        except ValidationError as exc:
            apply_service_errors(form, exc)
            return self.form_invalid(form)
        notifications.notify_admins(
            kind="material",
            message=_("%(who)s: “%(name)s” materiali qo'shildi.")
            % {"who": self.request.user.display_name, "name": material.name},
            url=reverse("inventory:material_list"),
        )
        return redirect(reverse("inventory:kirim") + f"?material={material.pk}")


class MaterialUpdateView(WarehouseAdminRequiredMixin, MaterialFormContextMixin, UpdateView):
    model = BaseMaterial
    form_class = MaterialForm
    template_name = "inventory/material_form.html"
    context_object_name = "material"

    def form_valid(self, form):
        try:
            with transaction.atomic():
                form.create_pending_category()
                material = services.update_material(
                    self.object,
                    changes={field: form.cleaned_data[field] for field in form.Meta.fields},
                    dimensions={field: form.cleaned_data.get(field) for field in ("length_mm", "width_mm")},
                )
        except ValidationError as exc:
            apply_service_errors(form, exc)
            return self.form_invalid(form)
        messages.success(self.request, _("“%(name)s” saqlandi.") % {"name": material.name})
        return redirect("inventory:material_list")


class KirimView(WarehouseAdminRequiredMixin, FormView):
    """Kirim — stock arrival entry."""

    form_class = KirimForm
    template_name = "inventory/kirim_form.html"

    def get_initial(self):
        initial = super().get_initial()
        initial["idempotency_key"] = uuid4()
        category = self.request.GET.get("category", "")
        if category in category_codes():
            initial["category"] = category
        material_id = self.request.GET.get("material")
        if material_id and material_id.isdigit():
            material = BaseMaterial.objects.filter(pk=int(material_id), is_active=True).first()
            if material:
                initial["material"] = material.pk
                initial["category"] = material.category
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        category = context["form"]["category"].value()
        materials = context["form"].fields["material"].queryset.select_related("whole_stock")
        dimension_categories = offcut_category_codes()
        context["material_meta"] = {
            str(m.pk): {
                "name": m.name,
                "label": f"{m.name} ({m.unit_short})",
                "category": m.category,
                "unit": m.unit_short,
                "integer": m.requires_integer_quantity,
                "price": str(m.unit_price_usd),
                "stock": str(getattr(getattr(m, "whole_stock", None), "quantity", "0")),
                "dims": (
                    f"{m.whole_stock.length_mm} × {m.whole_stock.width_mm} mm"
                    if m.category in dimension_categories
                    and getattr(getattr(m, "whole_stock", None), "length_mm", None)
                    and getattr(getattr(m, "whole_stock", None), "width_mm", None)
                    else ""
                ),
            }
            for m in materials
        }
        context["kirim_materials"] = [
            {"id": str(m.pk), "label": f"{m.name} ({m.unit_short})", "category": m.category}
            for m in materials
        ]
        recent = InventoryTransaction.objects.kirim().select_related("material", "user", "reversal")
        if category in category_codes():
            recent = recent.filter(material__category=category)
        context["recent_kirim"] = recent[:10]
        return context

    def form_valid(self, form):
        try:
            entry = services.record_kirim(user=self.request.user, **form.service_kwargs())
        except ValidationError as exc:
            if hasattr(exc, "error_dict"):
                for field in ("unit_price_usd", "total_price_usd"):
                    for error in exc.error_dict.pop(field, []):
                        form.add_error("price_usd", error)
            apply_service_errors(form, exc)
            return self.form_invalid(form)
        notifications.notify_admins(
            kind="arrival",
            message=_("%(who)s kirim yozdi: %(name)s +%(amount)s %(unit)s, %(total)s. Yangi o'rtacha narx: %(price)s.")
            % {
                "who": self.request.user.display_name,
                "name": entry.material.name,
                "amount": fmt_qty(entry.quantity_changed),
                "unit": entry.material.unit_short,
                "total": f"${entry.total_price_usd:,.2f}",
                "price": f"${entry.material.unit_price_usd:,.4f}",
            },
            url=reverse("inventory:kirim"),
        )
        category = form.cleaned_data.get("category")
        return redirect(f"{reverse('inventory:kirim')}?category={category}" if category else "inventory:kirim")


class ReportView(WarehouseAdminRequiredMixin, ListView):
    """Monthly consumption history with filters by month, category, worker and material."""

    template_name = "inventory/reports.html"
    context_object_name = "transactions"
    paginate_by = 50

    def get_filter_form(self) -> ReportFilterForm:
        data = self.request.GET.copy()
        if "month" not in data and not any(data.get(key) for key in ReportFilterForm.base_fields):
            data["month"] = timezone.localdate().strftime("%Y-%m")
        return ReportFilterForm(data)

    def get_queryset(self):
        self.filter_form = self.get_filter_form()
        return selectors.filter_transactions(include_corrections=True, **self.filter_form.selector_kwargs())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        qs = self.object_list
        context.update(
            {
                "filter_form": self.filter_form,
                "totals": selectors.transaction_totals(qs),
                "expense_totals": selectors.expense_totals(
                    selectors.filter_expenses(month=self.filter_form.selector_kwargs().get("month"))
                ),
                "by_material": selectors.consumption_by_material(qs),
                "by_worker": selectors.consumption_by_worker(qs),
                "export_query": self.filter_form.data.urlencode(),
            }
        )
        return context


class ExpenseListCreateView(WarehouseAdminRequiredMixin, ListView):
    """Admin: record and review operating expenses (nalog, produkta, stanok)."""

    template_name = "inventory/expenses.html"
    context_object_name = "expenses"
    paginate_by = 50

    def get_filter_form(self) -> ExpenseFilterForm:
        data = self.request.GET.copy()
        if "month" not in data and "category" not in data:
            data["month"] = timezone.localdate().strftime("%Y-%m")
        return ExpenseFilterForm(data, auto_id="expense_filter_%s")

    def get_queryset(self):
        self.filter_form = self.get_filter_form()
        return selectors.filter_expenses(**self.filter_form.selector_kwargs())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        qs = self.object_list
        context.update(
            {
                "form": kwargs.get("form") or ExpenseForm(),
                "mobile_form": kwargs.get("mobile_form") or ExpenseForm(auto_id="mobile_%s"),
                "filter_form": self.filter_form,
                "totals": selectors.expense_totals(qs),
                "export_query": self.filter_form.data.urlencode(),
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        form = ExpenseForm(request.POST)
        mobile_form = ExpenseForm(request.POST, auto_id="mobile_%s")
        if form.is_valid():
            data = form.cleaned_data
            try:
                entry = services.record_expense(
                    user=request.user,
                    category=data["category"],
                    title=data["title"],
                    amount_usd=data["amount_usd"],
                    expense_date=data["expense_date"],
                    notes=data.get("notes", ""),
                )
            except ValidationError as exc:
                apply_service_errors(form, exc)
                apply_service_errors(mobile_form, exc)
            else:
                messages.success(
                    request,
                    _("Xarajat saqlandi: %(title)s — %(amount)s.")
                    % {"title": entry.title, "amount": f"${entry.amount_usd:,.2f}"},
                )
                return redirect("inventory:expenses")
        self.object_list = self.get_queryset()
        return self.render_to_response(self.get_context_data(form=form, mobile_form=mobile_form))


def _csv_safe(value) -> str:
    """Neutralise spreadsheet formula injection in free-text cells."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


class _Echo:
    """Write-target for csv.writer that yields each row for StreamingHttpResponse."""

    def write(self, value):
        return value


class ExpenseExportView(WarehouseAdminRequiredMixin, View):
    def get(self, request):
        form = ExpenseFilterForm(request.GET)
        qs = selectors.filter_expenses(**form.selector_kwargs())
        month = form.cleaned_data.get("month") if form.is_valid() else None
        filename = f"qoshimcha-xarajatlar-{month:%Y-%m}.csv" if month else "qoshimcha-xarajatlar.csv"

        def rows():
            writer = csv.writer(_Echo())
            yield "\ufeff"
            yield writer.writerow([_("Sana"), _("Turi"), _("Xarajat nomi"), _("Summa (USD)"), _("Kim kiritdi"), _("Izoh")])
            for exp in qs.iterator(chunk_size=500):
                yield writer.writerow(
                    [
                        exp.expense_date.strftime("%Y-%m-%d"),
                        _csv_safe(expense_category_label(exp.category)),
                        _csv_safe(exp.title),
                        f"{exp.amount_usd}",
                        _csv_safe(exp.created_by.display_name),
                        _csv_safe(exp.notes),
                    ]
                )

        response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class ReportExportView(WarehouseAdminRequiredMixin, View):
    def get(self, request):
        form = ReportFilterForm(request.GET)
        qs = selectors.filter_transactions(include_corrections=True, **form.selector_kwargs())
        month = form.cleaned_data.get("month") if form.is_valid() else None
        filename = f"ombor-harakatlari-{month:%Y-%m}.csv" if month else "ombor-harakatlari.csv"

        def rows():
            writer = csv.writer(_Echo())
            yield "﻿"
            yield writer.writerow(
                [
                    _("Sana"),
                    _("Turi"),
                    _("Material"),
                    _("Kategoriya"),
                    _("Miqdor"),
                    _("Birlik"),
                    _("Birlik narxi (USD)"),
                    _("Jami (USD)"),
                    _("Qoldiq o'lchami (mm)"),
                    _("Ishchi"),
                    _("Izoh"),
                ]
            )
            for txn in qs.iterator(chunk_size=500):
                yield writer.writerow(
                    [
                        timezone.localtime(txn.created_at).strftime("%Y-%m-%d %H:%M"),
                        transaction_type_label(txn.transaction_type),
                        _csv_safe(txn.material.name),
                        _csv_safe(txn.material.category_short),
                        f"{txn.quantity_changed}",
                        unit_short_label(txn.movement_unit),
                        f"{txn.unit_price_usd}",
                        f"{txn.total_price_usd}",
                        f"{txn.offcut_length_mm}x{txn.offcut_width_mm}" if txn.is_offcut and txn.offcut_length_mm else "",
                        _csv_safe(txn.user.display_name),
                        _csv_safe(txn.notes),
                    ]
                )

        response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response


class ExpensePdfExportView(WarehouseAdminRequiredMixin, View):
    def get(self, request):
        form = PdfDateRangeForm(request.GET)
        if not form.is_valid():
            return HttpResponseBadRequest(_("Sana oralig'i noto'g'ri."))
        start, end = form.cleaned_data.get("start_date"), form.cleaned_data.get("end_date")
        qs = selectors.filter_expenses(start_date=start, end_date=end)
        totals = selectors.expense_totals(qs)

        rows = [
            [
                exp.expense_date.strftime("%Y-%m-%d"),
                expense_category_label(exp.category),
                exp.title,
                usd(exp.amount_usd),
                exp.created_by.display_name,
                exp.notes or "—",
            ]
            for exp in qs.order_by("expense_date", "pk").iterator(chunk_size=500)
        ]
        pdf_bytes = render_pdf_table(
            title=_("Qo'shimcha xarajatlar"),
            period_label=format_period_label(start, end, fallback=_("Barcha davr")),
            headers=[_("Sana"), _("Turi"), _("Nomi"), _("Summa"), _("Kim kiritdi"), _("Izoh")],
            rows=rows,
            col_widths=[0.9, 1.1, 2.4, 1.0, 1.5, 2.4],  # relative: the table fills the page
            right_align_cols={3},
            totals_row=["", "", _("Jami"), usd(totals["total_usd"]), "", ""],
        )
        filename = "qoshimcha-xarajatlar.pdf"
        if start or end:
            filename = f"qoshimcha-xarajatlar-{(start or end):%Y-%m-%d}.pdf"
        return pdf_response(pdf_bytes, filename)


class ReportPdfExportView(WarehouseAdminRequiredMixin, View):
    def get(self, request):
        form = PdfDateRangeForm(request.GET)
        if not form.is_valid():
            return HttpResponseBadRequest(_("Sana oralig'i noto'g'ri."))
        start, end = form.cleaned_data.get("start_date"), form.cleaned_data.get("end_date")
        qs = selectors.filter_transactions(start_date=start, end_date=end, include_corrections=True)
        totals = selectors.transaction_totals(qs)

        rows = [
            [
                timezone.localtime(txn.created_at).strftime("%Y-%m-%d %H:%M"),
                transaction_type_label(txn.transaction_type),
                txn.material.name,
                f"{qty(txn.quantity_changed)} {unit_short_label(txn.movement_unit)}",
                usd(txn.total_price_usd),
                txn.user.display_name,
            ]
            for txn in qs.order_by("created_at", "pk").iterator(chunk_size=500)
        ]
        pdf_bytes = render_pdf_table(
            title=_("Ombor harakatlari"),
            period_label=format_period_label(start, end, fallback=_("Barcha davr")),
            headers=[_("Sana"), _("Turi"), _("Material"), _("Miqdor"), _("Summa"), _("Ishchi")],
            rows=rows,
            col_widths=[1.3, 1.0, 2.6, 1.0, 1.0, 1.5],  # relative: the table fills the page
            right_align_cols={3, 4},
            totals_row=["", "", _("Sof farq"), "", usd(totals["kirim_usd"] - totals["chiqim_usd"]), ""],
        )
        filename = "ombor-harakatlari.pdf"
        if start or end:
            filename = f"ombor-harakatlari-{(start or end):%Y-%m-%d}.pdf"
        return pdf_response(pdf_bytes, filename)


# ---------------------------------------------------------------------------
# Bell menu: mark entries read (admin only, POST)
# ---------------------------------------------------------------------------
class NotificationReadView(WarehouseAdminRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request, key):
        if not notifications.mark_read(request.user, request.session, key):
            return JsonResponse({"ok": False}, status=404)
        return JsonResponse({"ok": True}, headers={"Cache-Control": "private, no-store"})


class NotificationReadAllView(WarehouseAdminRequiredMixin, View):
    http_method_names = ["post"]

    def post(self, request):
        notifications.mark_all_read(request.user, request.session)
        return JsonResponse({"ok": True}, headers={"Cache-Control": "private, no-store"})
