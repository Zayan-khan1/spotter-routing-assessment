from django.db import models


class Station(models.Model):
    opis_id = models.PositiveIntegerField(unique=True)
    name = models.CharField(max_length=220)
    address = models.CharField(max_length=255)
    city = models.CharField(max_length=100)
    state = models.CharField(max_length=2)
    rack_id = models.CharField(max_length=24)
    price = models.DecimalField(max_digits=12, decimal_places=8)
    latitude = models.FloatField(null=True)
    longitude = models.FloatField(null=True)
    coordinate_source = models.CharField(max_length=100, blank=True)

    class Meta:
        indexes = [models.Index(fields=["latitude", "longitude"], name="station_coordinates_idx")]
        constraints = [models.CheckConstraint(condition=models.Q(price__gt=0), name="station_price_positive")]
