from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from apps.core.mixins import CompanyAdminRequiredMixin
from apps.serop import service
from apps.serop.models import SeropSharedServer


class ServersView(CompanyAdminRequiredMixin, View):
    """Owners and admins register the servers projects are hosted on.

    The password is encrypted on the way in and is never rendered again; the
    list only says whether one is stored.
    """

    def get(self, request):
        servers = SeropSharedServer.objects.filter(company=request.company).prefetch_related("products")
        return render(request, "serop/servers.html", {"servers": servers, "values": {}})

    def post(self, request):
        values = {k: (request.POST.get(k) or "").strip() for k in ("name", "host", "username")}
        password = request.POST.get("password") or ""
        problems = service.server_problems(values, password)
        if problems:
            too_long = [f"{k.title()}: {v}" for k, v in problems.items() if v != "This is required."]
            missing = [k for k, v in problems.items() if v == "This is required."]
            messages.error(request, " ".join(too_long) or "Fill in " + ", ".join(missing) + ".")
            servers = SeropSharedServer.objects.filter(company=request.company).prefetch_related("products")
            return render(request, "serop/servers.html", {"servers": servers, "values": values}, status=400)

        server = service.add_server(request.company, request.user, values, password)
        messages.success(request, f"Server '{server.name}' added.")
        return redirect("serop_web:servers")


class ServerDeleteView(CompanyAdminRequiredMixin, View):
    def post(self, request, pk):
        server = get_object_or_404(SeropSharedServer, pk=pk, company=request.company)
        name = service.remove_server(server, request.user)
        messages.success(request, f"Server '{name}' removed. Projects hosted on it no longer have a server.")
        return redirect("serop_web:servers")
