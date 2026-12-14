from django.apps import AppConfig


class RiskConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'risk'
    verbose_name = 'Risk & fraud monitoring'

    def ready(self):
        from risk import signals  # noqa: F401  (connects the witness hooks)
