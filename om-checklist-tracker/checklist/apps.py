from django.apps import AppConfig


def _invalidate_checklist_caches(**kwargs):
    from checklist.services.rewards import invalidate_rankings_cache
    from dgpr.services.analytics import invalidate_analytics_cache

    invalidate_rankings_cache()
    invalidate_analytics_cache()


class ChecklistConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "checklist"

    def ready(self):
        from django.db.models.signals import post_delete, post_save

        from checklist.models import (
            ChecklistTemplate,
            GlobalSettings,
            MonthlyRewardRecord,
            Site,
            SiteChecklist,
            SiteIncharge,
            Submission,
        )

        for model_cls in (
            Site,
            ChecklistTemplate,
            SiteChecklist,
            Submission,
            SiteIncharge,
            MonthlyRewardRecord,
            GlobalSettings,
        ):
            post_save.connect(_invalidate_checklist_caches, sender=model_cls, dispatch_uid=f"inv_cl_save_{model_cls.__name__}")
            post_delete.connect(_invalidate_checklist_caches, sender=model_cls, dispatch_uid=f"inv_cl_del_{model_cls.__name__}")
