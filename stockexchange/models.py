from django.conf import settings
from django.db import models


class FollowedCompany(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="followed_companies",
    )
    symbol = models.CharField(max_length=20)
    company_name = models.CharField(max_length=120, blank=True)
    shares = models.DecimalField(max_digits=14, decimal_places=4, default=1)
    entry_price = models.DecimalField(max_digits=14, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("user", "symbol")
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.username} - {self.symbol}"


class UserProfile(models.Model):
    AVATAR_COLORS = [
        ("blue", "Blue"),
        ("emerald", "Emerald"),
        ("indigo", "Indigo"),
        ("violet", "Violet"),
        ("amber", "Amber"),
        ("rose", "Rose"),
    ]
    PERIOD_CHOICES = [
        ("1d", "1 Day"),
        ("5d", "5 Days"),
        ("1mo", "1 Month"),
        ("1y", "1 Year"),
    ]
    REFRESH_CHOICES = [
        (1, "1 second"),
        (5, "5 seconds"),
        (10, "10 seconds"),
        (15, "15 seconds"),
        (30, "30 seconds"),
        (60, "60 seconds"),
    ]
    CURRENCY_CHOICES = [
        ("USD", "USD ($)"),
        ("INR", "INR (₹)"),
        ("EUR", "EUR (€)"),
        ("GBP", "GBP (£)"),
    ]
    CURRENCY_SYMBOLS = {
        "USD": "$",
        "INR": "₹",
        "EUR": "€",
        "GBP": "£",
    }
    AVATAR_CLASS_MAP = {
        "blue": "bg-blue-600",
        "emerald": "bg-emerald-600",
        "indigo": "bg-indigo-600",
        "violet": "bg-violet-600",
        "amber": "bg-amber-600",
        "rose": "bg-rose-600",
    }

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile",
    )
    display_name = models.CharField(max_length=80, blank=True)
    bio = models.TextField(max_length=300, blank=True)
    avatar_color = models.CharField(max_length=20, choices=AVATAR_COLORS, default="blue")
    avatar_image = models.FileField(upload_to="profile_images/", blank=True, null=True)
    default_ticker = models.CharField(max_length=20, default="AAPL")
    default_period = models.CharField(max_length=10, choices=PERIOD_CHOICES, default="1d")
    refresh_interval_seconds = models.PositiveIntegerField(choices=REFRESH_CHOICES, default=5)
    currency = models.CharField(max_length=10, choices=CURRENCY_CHOICES, default="USD")
    email_alerts = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def avatar_bg_class(self):
        return self.AVATAR_CLASS_MAP.get(self.avatar_color, "bg-blue-600")

    def __str__(self):
        return f"Profile({self.user.username})"


class PriceAlert(models.Model):
    CONDITION_CHOICES = [
        ("above", "Price goes above"),
        ("below", "Price goes below"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="price_alerts",
    )
    symbol = models.CharField(max_length=20)
    condition = models.CharField(max_length=10, choices=CONDITION_CHOICES, default="above")
    target_price = models.DecimalField(max_digits=14, decimal_places=2)
    is_active = models.BooleanField(default=True)
    triggered_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.username} - {self.symbol} {self.condition} ${self.target_price}"


class TradeLog(models.Model):
    SIDE_CHOICES = [
        ("BUY", "Buy"),
        ("SELL", "Sell"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="trade_logs",
    )
    symbol = models.CharField(max_length=20)
    company_name = models.CharField(max_length=120, blank=True)
    side = models.CharField(max_length=10, choices=SIDE_CHOICES, default="BUY")
    shares = models.DecimalField(max_digits=14, decimal_places=4)
    price = models.DecimalField(max_digits=14, decimal_places=2)
    note = models.CharField(max_length=200, blank=True)
    executed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-executed_at"]

    @property
    def total_value(self):
        return self.shares * self.price

    def __str__(self):
        return f"{self.user.username} - {self.side} {self.shares} {self.symbol} @ ${self.price}"
