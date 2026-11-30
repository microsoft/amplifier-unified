"""Exact shipped update checks: offline compatibility fixtures, never production.

Extracted from the named immutable Git objects. 0.137.3 has the identical
check function as 0.137.2. Tests verify hashes and execute these original
functions with controlled transport; no Git or network is needed at runtime.
"""

SOURCE_0_137_1 = '4eb11173bc1e5caab561bb3c54ca5d7d00ecf14c'
SHA256_0_137_1 = '705bbeb6ff433e9e2aebb21258030682508c00da09e49ea409fc7fbf9d2b8434'
CHECK_0_137_1 = r'''async def check():
    base=application_state()
    stage='release_metadata'
    try:
        from .update_checks import cached
        async def release_lookup():
            return await github_read(f'repos/{REPOSITORY}/releases/latest')
        data=json.loads(await cached(['release', REPOSITORY], release_lookup))
        if not isinstance(data,dict) or not isinstance(data.get('tag_name'),str):
            raise ValueError('Unsupported release metadata')
        tag=data['tag_name'];version=version_tuple(tag)
        if not version or data.get('draft') or data.get('prerelease'):raise ValueError('Unsupported release tag')
        stage='release_revision'
        async def tag_lookup():
            return await process('git','ls-remote',SOURCE,'refs/tags/'+tag,'refs/tags/'+tag+'^{}',env=git_environment(),timeout=30)
        output=await cached(['release-tag', SOURCE, tag], tag_lookup)
        rows=[line.split() for line in output.splitlines()]
        if any(len(row)!=2 for row in rows):raise ValueError('Invalid release tag response')
        revision=next((row[0] for row in rows if row[1].endswith('^{}')),rows[0][0] if rows else '')
        if not re.fullmatch('[0-9a-f]{40}',revision):raise ValueError('Release revision not found')
        current=version_tuple(__version__)
        ahead=version<current
        if version>current:
            # Read only this published, resolved commit; notes on main may describe
            # changes that are not yet installable. Older releases lack this file.
            from .release_notes import parse,history
            try:
                raw=await github_read(f'repos/{REPOSITORY}/contents/amplifier_web/release-notes.json?ref={revision}',raw=True,timeout=15)
                base['releaseNotes']=history(parse(raw,tag.removeprefix('v')),tag)
            except (ValueError,RuntimeError,TimeoutError):
                base['releaseNotesWarning']='Release notes for the available update could not be loaded. Installed release history is still available.'
        # An available app replaces this graph. Do not spend time checking the
        # old host's components against declarations about to be replaced.
        stage='components'
        component_updates = await components.updates(process, git_environment()) if version == current else []
        # Never downgrade a development host to an older published application.
        refresh_components = bool(component_updates) and not ahead
        return {**base,'status':'update' if version>current or refresh_components else 'current','latest':tag,'revision':revision,
            'componentUpdates':component_updates,
            'url':SOURCE+'/releases/tag/'+tag,'publishedAt':data.get('published_at'),'releaseBehind':ahead,
            'detail':('This installation is newer than the latest published release. Updates follow published releases, not the main branch.' if ahead
                      else 'A newer application release is available; installation restarts the host when idle.' if version>current
                      else 'Newer application components are available; installation restarts the host when idle.' if refresh_components
                      else 'The latest published application release is installed.')}
    except (ValueError,KeyError,RuntimeError,TimeoutError,OSError) as error:
        # Closed facts only: subprocess/HTTP exception text can contain account,
        # endpoint and filesystem data. Never publish it as recovery guidance.
        reason=('timeout' if isinstance(error,TimeoutError) else
                'git_missing' if stage=='release_revision' and isinstance(error,FileNotFoundError) else
                'invalid_response' if isinstance(error,(ValueError,KeyError)) else 'unavailable')
        detail=('Git is not available to this running host. Install Git or use the installer-managed launcher, then check for updates again.'
                if reason=='git_missing' else _RELEASE_CHECK_DETAILS[stage])
        from .update_checks import RegistryLookupFailure, lookup_guidance
        if stage=='components' and isinstance(error,RegistryLookupFailure):
            # The registry lookup of a component failed: say which kind, in plain words.
            reason=error.reason
            detail=lookup_guidance(reason,application=True)
        return {**base,'status':'check_failed','checkStage':stage,'checkReason':reason,
                'detail':detail+' No update was installed by this check.'}
'''

SOURCE_0_137_2 = '8d4c874c1d065f6911a0b4318589f747bb42d0ac'
SHA256_0_137_2 = '357854668883b64c0582f7f34e9e92145da742c96a6fa6f0868f6f02352026a3'
CHECK_0_137_2 = r'''async def check():
    base=application_state()
    stage='release_metadata'
    try:
        from .update_checks import cached
        async def release_lookup():
            return await github_read(f'repos/{REPOSITORY}/releases/latest')
        data=json.loads(await cached(['release', REPOSITORY], release_lookup))
        if not isinstance(data,dict) or not isinstance(data.get('tag_name'),str):
            raise ValueError('Unsupported release metadata')
        tag=data['tag_name'];version=version_tuple(tag)
        if not version or data.get('draft') or data.get('prerelease'):raise ValueError('Unsupported release tag')
        stage='release_revision'
        from .consumer_updates import running_runtime, release_revision, release_delivery
        packaged = running_runtime()
        if packaged is not None:
            async def consumer_tag_lookup():
                return await release_revision(github_read, tag)
            revision = await cached(['consumer-release-tag', SOURCE, tag], consumer_tag_lookup)
            delivery = await release_delivery(tag, revision, packaged.manifest['target'])
            base['consumerBundle'] = delivery
        else:
            async def tag_lookup():
                return await process('git','ls-remote',SOURCE,'refs/tags/'+tag,'refs/tags/'+tag+'^{}',env=git_environment(),timeout=30)
            output=await cached(['release-tag', SOURCE, tag], tag_lookup)
            rows=[line.split() for line in output.splitlines()]
            if any(len(row)!=2 for row in rows):raise ValueError('Invalid release tag response')
            revision=next((row[0] for row in rows if row[1].endswith('^{}')),rows[0][0] if rows else '')
            if not re.fullmatch('[0-9a-f]{40}',revision):raise ValueError('Release revision not found')
        current=version_tuple(__version__)
        ahead=version<current
        if version>current:
            # Read only this published, resolved commit; notes on main may describe
            # changes that are not yet installable. Older releases lack this file.
            from .release_notes import parse,history
            try:
                raw=await github_read(f'repos/{REPOSITORY}/contents/amplifier_web/release-notes.json?ref={revision}',raw=True,timeout=15)
                base['releaseNotes']=history(parse(raw,tag.removeprefix('v')),tag)
            except (ValueError,RuntimeError,TimeoutError):
                base['releaseNotesWarning']='Release notes for the available update could not be loaded. Installed release history is still available.'
        # An available app replaces this graph. Do not spend time checking the
        # old host's components against declarations about to be replaced.
        stage='components'
        component_updates = await components.updates(process, git_environment()) if version == current and packaged is None else []
        # Never downgrade a development host to an older published application.
        refresh_components = bool(component_updates) and not ahead
        return {**base,'status':'update' if version>current or refresh_components else 'current','latest':tag,'revision':revision,
            'componentUpdates':component_updates,
            'url':SOURCE+'/releases/tag/'+tag,'publishedAt':data.get('published_at'),'releaseBehind':ahead,
            'detail':('This installation is newer than the latest published release. Updates follow published releases, not the main branch.' if ahead
                      else 'A newer application release is available; installation restarts the host when idle.' if version>current
                      else 'Newer application components are available; installation restarts the host when idle.' if refresh_components
                      else 'The latest published application release is installed.')}
    except (ValueError,KeyError,RuntimeError,TimeoutError,OSError) as error:
        # Closed facts only: subprocess/HTTP exception text can contain account,
        # endpoint and filesystem data. Never publish it as recovery guidance.
        reason=('timeout' if isinstance(error,TimeoutError) else
                'git_missing' if stage=='release_revision' and isinstance(error,FileNotFoundError) else
                'invalid_response' if isinstance(error,(ValueError,KeyError)) else 'unavailable')
        detail=('Git is not available to this running host. Install Git or use the installer-managed launcher, then check for updates again.'
                if reason=='git_missing' else _RELEASE_CHECK_DETAILS[stage])
        from .update_checks import RegistryLookupFailure, lookup_guidance
        if stage=='components' and isinstance(error,RegistryLookupFailure):
            # The registry lookup of a component failed: say which kind, in plain words.
            reason=error.reason
            detail=lookup_guidance(reason,application=True)
        return {**base,'status':'check_failed','checkStage':stage,'checkReason':reason,
                'detail':detail+' No update was installed by this check.'}
'''
