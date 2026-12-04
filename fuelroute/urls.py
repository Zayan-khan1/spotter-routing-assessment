from django.urls import path

from planner import views

urlpatterns = [
    path("", views.route_map, name="route-map"),
    path("map/<uuid:plan_id>/", views.saved_route_map, name="saved-route-map"),
    path("api/v1/trips/plan/", views.plan_trip, name="plan-trip"),
]
