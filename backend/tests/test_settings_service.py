"""
Unit tests for SettingsService

Tests the core functionality of system settings management including:
- Settings retrieval and filtering
- Setting updates with validation
- Audit trail creation
- Statistics generation
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from app.models.system_setting import SettingCategory, SettingType, SystemSetting
from app.services.settings_service import SettingsService


class TestSettingsService:
    """Test suite for SettingsService"""

    @pytest.fixture
    def mock_db(self):
        """Create a mock database session"""
        db = MagicMock()
        db.execute = MagicMock()
        db.commit = MagicMock()
        db.rollback = MagicMock()
        return db

    @pytest.fixture
    def service(self, mock_db):
        """Create a SettingsService instance with mocked dependencies"""
        return SettingsService(mock_db)

    @pytest.fixture
    def sample_setting(self):
        """Create a sample setting for testing"""
        setting = SystemSetting()
        setting.id = 1
        setting.key = "logging.log_retention_days"
        setting.value = 30
        setting.value_type = SettingType.NUMBER
        setting.category = SettingCategory.LOGGING
        setting.description = "Days to retain system logs before cleanup"
        setting.default_value = 30
        setting.requires_restart = False
        setting.is_sensitive = False
        setting.is_readonly = False
        setting.created_at = datetime.now(timezone.utc)
        setting.updated_at = datetime.now(timezone.utc)
        return setting

    async def test_get_all_settings(self, service, mock_db, sample_setting):
        """Test retrieving all settings"""
        # Mock database query for SQLAlchemy 2.0 Core API (not ORM)
        # Service uses: self.db.query(SystemSetting).order_by(...).limit(...).offset(...).all()
        mock_query = MagicMock()
        mock_query.order_by.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.offset.return_value = mock_query
        mock_query.all.return_value = [sample_setting]
        mock_db.query.return_value = mock_query

        # Call service method
        settings = await service.get_all_settings(limit=100, offset=0)

        # Verify results
        assert len(settings) == 1
        assert settings[0]["key"] == "logging.log_retention_days"
        assert settings[0]["value"] == 30
        assert settings[0]["is_sensitive"] is False

    async def test_get_single_setting(self, service, mock_db, sample_setting):
        """Test retrieving a single setting using get_all_settings with filter"""
        # Note: Service doesn't have get_setting() method, use get_all_settings instead
        mock_query = MagicMock()
        mock_query.order_by.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.offset.return_value = mock_query
        mock_query.all.return_value = [sample_setting]
        mock_db.query.return_value = mock_query

        # Call service method to get all settings
        settings = await service.get_all_settings(limit=1, offset=0)

        # Verify we can retrieve a specific setting
        assert len(settings) == 1
        assert settings[0]["key"] == "logging.log_retention_days"
        assert settings[0]["value"] == 30

    async def test_update_setting_success(self, service, mock_db, sample_setting):
        """Test successfully updating a setting"""
        # Mock database operations
        mock_db.get.return_value = sample_setting

        # Call service method
        result = await service.update_setting(
            setting_id=1,
            new_value=60,
            user_id=1,
            ip_address="127.0.0.1",
            change_reason="Testing update",
        )

        # Verify results
        assert result["key"] == "logging.log_retention_days"
        assert result["value"] == 60
        mock_db.commit.assert_called()

    async def test_update_setting_validation_error(self, service, mock_db, sample_setting):
        """Test setting update with invalid value type"""
        # Mock database operations
        mock_db.get.return_value = sample_setting

        # Attempt to update with wrong type (match actual error message from service)
        with pytest.raises(ValueError, match="Cannot convert .* to number"):
            await service.update_setting(
                setting_id=1,
                new_value="invalid_string",  # Should be number
                user_id=1,
            )

    async def test_update_readonly_setting(self, service, mock_db):
        """Test attempting to update a read-only setting"""
        # Create readonly setting
        readonly_setting = SystemSetting()
        readonly_setting.id = 1
        readonly_setting.key = "system.version"
        readonly_setting.value = "1.0.0"
        readonly_setting.value_type = SettingType.STRING
        readonly_setting.category = SettingCategory.FEATURES
        readonly_setting.is_readonly = True

        mock_db.get.return_value = readonly_setting

        # Attempt to update
        with pytest.raises(ValueError, match="read-only"):
            await service.update_setting(setting_id=1, new_value="2.0.0", user_id=1)

    @pytest.mark.parametrize(
        ("key", "reason"),
        [
            ("cache.default_ttl", "CACHE_DEFAULT_TTL environment variable"),
            ("pipeline.hgnc_batch_size", "nothing in the application reads it"),
        ],
    )
    async def test_setting_without_a_reader_is_read_only(
        self, service, mock_db, sample_setting, key, reason
    ):
        """An edit that would change nothing is refused, and the list says so."""
        sample_setting.key = key
        mock_db.get.return_value = sample_setting
        with pytest.raises(ValueError, match=reason):
            await service.update_setting(setting_id=1, new_value=60, user_id=1)
        mock_db.commit.assert_not_called()

        mock_db.query.return_value.order_by.return_value.limit.return_value.offset.return_value.all.return_value = [  # noqa: E501
            sample_setting
        ]
        row = (await service.get_all_settings())[0]
        assert row["is_readonly"] is True
        assert row["is_applied"] is False

    @pytest.mark.parametrize("value", [0, -5, 1.5, 100000])
    async def test_out_of_range_value_is_refused(self, service, mock_db, sample_setting, value):
        """Zero days would delete every log; zero attempts would lock every account."""
        mock_db.get.return_value = sample_setting
        with pytest.raises(ValueError, match="whole number from 1 to 3650"):
            await service.update_setting(setting_id=1, new_value=value, user_id=1)

    async def test_sensitive_value_masking(self, service, mock_db):
        """Test that sensitive values are masked in responses"""
        # Create sensitive setting
        sensitive_setting = SystemSetting()
        sensitive_setting.id = 1
        sensitive_setting.key = "security.jwt_secret_key"
        sensitive_setting.value = "super-secret-key-12345"
        sensitive_setting.value_type = SettingType.STRING
        sensitive_setting.category = SettingCategory.SECURITY
        sensitive_setting.is_sensitive = True
        sensitive_setting.description = "JWT secret"
        sensitive_setting.default_value = "changeme"
        sensitive_setting.requires_restart = True
        sensitive_setting.is_readonly = False
        sensitive_setting.updated_at = datetime.now(timezone.utc)
        sensitive_setting.updated_by_id = None

        # Mock database query
        mock_query = MagicMock()
        mock_query.order_by.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.offset.return_value = mock_query
        mock_query.all.return_value = [sensitive_setting]
        mock_db.query.return_value = mock_query

        # Get all settings (which includes masking)
        results = await service.get_all_settings(limit=100, offset=0)

        # Verify value is masked
        assert len(results) == 1
        assert results[0]["value"] == "***MASKED***"

    async def test_get_stats(self, service, mock_db):
        """Test retrieving settings statistics"""
        # Mock database query results for ORM .query().scalar() pattern
        # Service uses: self.db.query(func.count(...)).scalar()

        # Mock for total count query
        mock_query_total = MagicMock()
        mock_query_total.scalar.return_value = 13

        # Mock for requires_restart count
        mock_query_restart = MagicMock()
        mock_query_restart.filter.return_value = mock_query_restart
        mock_query_restart.scalar.return_value = 5

        # Mock for recent changes count
        mock_query_recent = MagicMock()
        mock_query_recent.filter.return_value = mock_query_recent
        mock_query_recent.scalar.return_value = 2

        # Set up mock to return different query objects for different queries
        mock_db.query.side_effect = [mock_query_total, mock_query_restart, mock_query_recent]

        # Call service method
        stats = await service.get_stats()

        # Verify results
        assert stats["total"] == 13
        assert stats["requires_restart"] == 5
        assert stats["recent_changes_24h"] == 2

    async def test_audit_trail_creation(self, service, mock_db, sample_setting):
        """Test that audit trail is created on setting update"""
        # Mock database operations
        mock_db.get.return_value = sample_setting

        # Update setting
        await service.update_setting(
            setting_id=1,
            new_value=60,
            user_id=1,
            ip_address="192.168.1.1",
            user_agent="Mozilla/5.0",
            change_reason="Performance optimization",
        )

        # Verify audit log was added
        # This would check that the audit log entry was added to the database
        # In a real test, we'd verify the SettingAuditLog object was created
        mock_db.add.assert_called()

    async def test_category_filtering(self, service, mock_db, sample_setting):
        """Test filtering settings by category"""
        # Mock database query with filter chaining
        mock_query = MagicMock()
        mock_query.filter.return_value = mock_query  # Allow chaining
        mock_query.order_by.return_value = mock_query
        mock_query.limit.return_value = mock_query
        mock_query.offset.return_value = mock_query
        mock_query.all.return_value = [sample_setting]
        mock_db.query.return_value = mock_query

        # Get settings filtered by category
        settings = await service.get_all_settings(
            category=SettingCategory.LOGGING, limit=100, offset=0
        )

        # Verify filtering was applied
        assert len(settings) == 1
        assert settings[0]["category"] == "logging"
        # Verify filter was called
        mock_query.filter.assert_called_once()


@pytest.mark.asyncio
class TestSettingsIntegration:
    """Integration tests for settings management"""

    async def test_full_update_workflow(self):
        """Test complete setting update workflow with real database"""
        # This would be an integration test with a real test database
        # Testing: retrieve → validate → update → verify → check audit
        pass

    async def test_concurrent_updates(self):
        """Test handling concurrent updates to the same setting"""
        # Test that concurrent updates are handled safely
        pass

    async def test_cache_invalidation_on_update(self):
        """Test that cache is invalidated when settings are updated"""
        # Verify cache is properly cleared after update
        pass
