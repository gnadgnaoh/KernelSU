bool only_manager(void)
{
	return is_manager();
}

bool only_root(void)
{
	return current_uid().val == 0;
}

/*
 * tiann #4000 checks only the SELinux permission. Keep the uid 0 check as
 * well: with SELinux permissive, avc_has_perm() lets every domain through.
 */
bool require_load_policy_perm(void)
{
	return only_root() &&
	       ksu_avc_has_perm_compat(ksu_current_sid(), SECINITSID_SECURITY, SECCLASS_SECURITY,
				       SECURITY__LOAD_POLICY, NULL) == 0;
}

bool manager_or_root(void)
{
	return current_uid().val == 0 || is_manager();
}

bool always_allow(void)
{
	return true;
}

bool allowed_for_su(void)
{
	return is_manager() || ksu_is_allow_uid_for_current(current_uid().val);

}
