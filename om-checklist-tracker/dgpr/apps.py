from django.apps import AppConfig


def _invalidate_dgpr_caches(**kwargs):
    from checklist.services.rewards import invalidate_rankings_cache
    from dgpr.services.analytics import invalidate_analytics_cache

    invalidate_rankings_cache()
    invalidate_analytics_cache()


class DgprConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "dgpr"
    verbose_name = "DGPR Generation & Performance"

    def ready(self):
        from django.db.models.signals import post_delete, post_save

        from dgpr.models import (
            DgprDailyRecord,
            DgprInverter,
            DgprInverterGeneration,
            DgprLowestInverterRemark,
            DgprMonthlyTarget,
        )

        for model_cls in (
            DgprInverter,
            DgprDailyRecord,
            DgprInverterGeneration,
            DgprMonthlyTarget,
            DgprLowestInverterRemark,
        ):
            post_save.connect(_invalidate_dgpr_caches, sender=model_cls, dispatch_uid=f"inv_dg_save_{model_cls.__name__}")
            post_delete.connect(_invalidate_dgpr_caches, sender=model_cls, dispatch_uid=f"inv_dg_del_{model_cls.__name__}")
