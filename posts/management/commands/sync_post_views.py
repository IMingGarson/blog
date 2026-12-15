from datetime import timedelta
from django.core.cache import cache
from django.core.management.base import BaseCommand
import logging
from django.db import DatabaseError, transaction
from django.utils import timezone
from posts.models import Post

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Sync yesterday's cached post view counts into DB using select_for_update and bulk_update."

    def handle(self, *args, **options):
        target_date = timezone.localdate() - timedelta(days=1)
        prefix = target_date.strftime("%Y%m%d")

        post_ids = list(Post.objects.values_list("id", flat=True))
        pending_deltas = {}
        keys_to_delete = []

        for post_id in post_ids:
            key = f"{prefix}:{post_id}"
            count = cache.get(key)
            if count is not None:
                delta = int(count)
                if delta > 0:
                    pending_deltas[post_id] = delta
                keys_to_delete.append(key)

        synced_count = 0

        if pending_deltas:
            try:
                with transaction.atomic():
                    posts_to_update = list(
                        Post.objects.select_for_update()
                        .filter(pk__in=pending_deltas.keys())
                        .only("id", "view_count")
                    )

                    updated_posts = []
                    for post in posts_to_update:
                        delta = pending_deltas.get(post.id, 0)
                        post.view_count = int(post.view_count or 0) + delta
                        updated_posts.append(post)

                    if updated_posts:
                        Post.objects.bulk_update(updated_posts, ["view_count"])

                    synced_count = len(updated_posts)
            except DatabaseError:
                logger.exception(
                    "Transaction rolled back while syncing post views for date=%s, post_ids=%s",
                    prefix,
                    list(pending_deltas.keys()),
                )
                self.stderr.write(
                    self.style.ERROR(
                        f"Transaction rolled back for {prefix}; cache keys preserved."
                    )
                )
                raise

        for key in keys_to_delete:
            cache.delete(key)

        for post_id in pending_deltas:
            cache.delete(f"external:post_detail:{post_id}")

        if pending_deltas:
            cache.delete("external:post_list:published")

        self.stdout.write(
            self.style.SUCCESS(
                f"Synced {synced_count} posts for {prefix} via bulk_update."
            )
        )
