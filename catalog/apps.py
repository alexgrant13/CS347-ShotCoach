from django.apps import AppConfig


class CatalogConfig(AppConfig):
    name = 'catalog'

    def ready(self):
        # Teach Pillow to open HEIC/HEIF photos (the iPhone default format)
        from pillow_heif import register_heif_opener
        register_heif_opener()

        # Connect the login/logout logging receivers
        from . import signals  # noqa: F401
