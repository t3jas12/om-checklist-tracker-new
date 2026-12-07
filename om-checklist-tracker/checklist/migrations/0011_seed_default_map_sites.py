from django.db import migrations


DEFAULT_SITES = [
    ("Auchandi", "Delhi", 28.8183, 77.0195, 140.0),
    ("Dhansa", "Delhi", 28.5453, 76.8758, 165.0),
    ("Jhatikara", "Delhi", 28.5567, 76.9436, 130.0),
    ("SPM Narmadapuram", "Madhya Pradesh", 22.7441, 77.7289, 240.0),
]


def seed_map_sites(apps, schema_editor):
    MapSite = apps.get_model("checklist", "MapSite")
    for name, state, lat, lon, mwh in DEFAULT_SITES:
        MapSite.objects.get_or_create(
            name=name,
            defaults={
                "state": state,
                "latitude": lat,
                "longitude": lon,
                "generation_mwh": mwh,
                "active": True,
            },
        )


def unseed_map_sites(apps, schema_editor):
    MapSite = apps.get_model("checklist", "MapSite")
    MapSite.objects.filter(name__in=[row[0] for row in DEFAULT_SITES]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("checklist", "0010_merge_20261207_1943"),
    ]

    operations = [
        migrations.RunPython(seed_map_sites, unseed_map_sites),
    ]
