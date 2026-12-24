import json, os, stat as stat_module, subprocess, sys, urllib.request, zipfile, shutil
from scripts import product, xmler
from copy import deepcopy
from xml.dom import minidom

def find_solution_file(projectPath, projectName):
    """Find the solution file, checking for both .sln and .slnx formats"""
    sln_path = "{}/{}.sln".format(projectPath, projectName)
    slnx_path = "{}/{}.slnx".format(projectPath, projectName)
    
    if os.path.exists(sln_path):
        return sln_path
    elif os.path.exists(slnx_path):
        return slnx_path
    else:
        return sln_path  # Default to .sln if neither exists
 
def parse(parser):
    parser.add_argument('-p', '--projectPath', type=str, required=True, help="Path to project")
    parser.add_argument('--resolvedModules', type=str, help="Project TypeO/cache/modules.json to use for module versions")
    parser.add_argument('--ignoreResolvedModules', action='store_true', help="Resolve declared dependencies without using the project cache")
    parser.add_argument('--graphOutput', type=str, help="Prepare the highest-version module graph and write its selection to this file")
    parser.add_argument('--resolutionTyperPath', type=str, help="TypeR script to use in generated dependency hooks")
    if os.name == 'nt':
        parser.add_argument('-c', '--cachePath',   type=str, default="",    help="Path to modules cache, defaults to '{{LOCALAPPDATA}}/TypeO/ModulesCache'")
    else:
        parser.add_argument('-c', '--cachePath',   type=str, default="",    help="Path to modules cache, defaults to '{{HOME}}/TypeO/ModulesCache'")

def do(args):
    graphOutput = getattr(args, "graphOutput", None)
    if graphOutput is not None:
        from scripts import resolvegraph
        from scripts import moduleinfo
        cachePath = os.path.abspath(args.cachePath or moduleinfo.defaultCachePath())
        with resolvegraph.cacheLock(cachePath):
            selected, cachePath = resolvegraph.prepare(args.projectPath, cachePath)
            entries = resolvegraph.entries(selected)
            with open(graphOutput, "w", encoding="utf-8") as output:
                json.dump({"Modules": entries}, output)
            selectedModules = {key: value[0] for key, value in selected.items()}
            args.cachePath = cachePath
            resolveProject(args, os.path.abspath(graphOutput), selectedModules, set())
        return
    resolvedPath = getattr(args, "resolvedModules", None)
    if resolvedPath is None and not getattr(args, "ignoreResolvedModules", False):
        candidate = os.path.join(args.projectPath, "TypeO", "cache", "modules.json")
        if os.path.isfile(candidate):
            resolvedPath = candidate
    resolvedModules = {}
    if resolvedPath is not None:
        resolvedPath = os.path.abspath(resolvedPath)
        with open(resolvedPath) as f:
            cache = json.load(f)
            for entry in cache["Modules"] + cache.get("AuxiliaryModules", []):
                selected = product.Dependency("{}@{}-{}".format(entry["Author"], entry["Name"], entry["Version"]))
                key = (selected.author, selected.name)
                if selected.local:
                    selected.version = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(resolvedPath))), selected.version))
                if key in resolvedModules and (resolvedModules[key].version, resolvedModules[key].local) != (selected.version, selected.local):
                    raise ValueError("Conflicting resolved versions for '{}' in {}".format(selected.name, resolvedPath))
                resolvedModules[key] = selected
    resolveProject(args, resolvedPath, resolvedModules, set())

def resolveProject(args, resolvedPath, resolvedModules, visited):
    projectKey = os.path.normcase(os.path.realpath(args.projectPath))
    if projectKey in visited:
        return
    visited.add(projectKey)
    project = product.load(args.projectPath)
    modulecachepath = args.cachePath

    if modulecachepath == "":
        if os.name == 'nt':
            modulecachepath = "{}/TypeO/ModulesCache".format(os.getenv('LOCALAPPDATA'))
        else:
            modulecachepath = "{}/TypeO/ModulesCache".format(os.getenv('HOME'))
    slnPath = find_solution_file(args.projectPath, project.name)
    projectTypes = [sub.type for sub in project.projects]

    print("Fetching dependencies for '{}'".format(project.name))

    expectedModules = {sub.name: {} for sub in project.projects}
    expectedNugets = {sub.name: set() for sub in project.projects}

    for dependency in project.dependencies:
        if dependency.projectTypes and not any(t in projectTypes for t in dependency.projectTypes) \
                and not dependency.usesMainAsDev(projectTypes):
            continue
        if not dependency.nuget:
            selected = resolvedModules.get((dependency.author, dependency.name))
            if selected is not None:
                dependency.version = selected.version
                dependency.local = selected.local
            elif dependency.local and resolvedPath is not None:
                dependency.version = os.path.abspath(os.path.join(args.projectPath, dependency.version))
        if dependency.local:
            localModulePath = "{}".format(dependency.version)
        else:
            localModulePath = "{}/{}/{}/{}".format(modulecachepath, dependency.author, dependency.name, dependency.version)
        
        if not os.path.isdir(localModulePath) and not dependency.local and not dependency.nuget:
            if resolvedPath is None:
                downloadAndExtractDependency(dependency, localModulePath)
            else:
                downloadAndExtractDependency(dependency, localModulePath, resolvedPath, modulecachepath)

        if resolvedPath is not None and not dependency.nuget:
            moduleArgs = deepcopy(args)
            moduleArgs.projectPath = localModulePath
            moduleArgs.cachePath = modulecachepath
            resolveProject(moduleArgs, resolvedPath, resolvedModules, visited)
        elif not dependency.nuget and os.path.isfile("{}/typeo.json".format(localModulePath)):
            # Modules cached before versions were stamped into csproj files still need their Version synced
            try:
                moduleProduct = product.load(localModulePath)
            except (KeyError, ValueError):
                moduleProduct = None
            if moduleProduct is not None:
                for moduleSub in moduleProduct.projects:
                    moduleCsPath = "{}/{}".format(localModulePath, moduleSub.csprojPath)
                    syncProjectVersion(moduleCsPath, moduleProduct, moduleSub)
                    if os.path.isfile(moduleCsPath):
                        updateResolutionHook(moduleCsPath, getattr(args, "resolutionTyperPath", None))
        
        localModuleProjectPath = "{0}/{1}/{1}.csproj".format(localModulePath, dependency.name)

        dependencyDevProjects = []
        if not dependency.nuget and ("dev" in projectTypes or dependency.usesMainAsDev(projectTypes)):
            dependencyDevProjects = [sub for sub in product.load(localModulePath).projects if sub.type == "dev"]

        for sub in project.projects:
            csPath = "{}/{}".format(args.projectPath, sub.csprojPath)
            if dependency.appliesTo(sub.type, projectTypes):
                if dependency.nuget:
                    expectedNugets[sub.name].add(dependency.name)
                else:
                    expectedModules[sub.name][dependency.name] = localModuleProjectPath
            csProjXML = xmler.load(csPath)
            if manipulateProject(csProjXML, csPath, localModuleProjectPath, dependency, sub.type, projectTypes):
                xmler.save(csProjXML, csPath)

            if sub.type == "dev" or (sub.type == "" and dependency.usesMainAsDev(projectTypes)):
                for devProject in dependencyDevProjects:
                    typeDDependency = deepcopy(dependency)
                    typeDDependency.name = devProject.name
                    localDevProjectPath = "{}/{}".format(localModulePath, devProject.csprojPath)
                    expectedModules[sub.name][devProject.name] = localDevProjectPath
                    csProjXML = xmler.load(csPath)
                    if manipulateProject(csProjXML, csPath, localDevProjectPath, typeDDependency, "dev", ["dev"]):
                        xmler.save(csProjXML, csPath)

    removedIncludes = set()
    for sub in project.projects:
        csPath = "{}/{}".format(args.projectPath, sub.csprojPath)
        syncProjectReferences(csPath, args.projectPath, project, sub)
        syncProjectVersion(csPath, project, sub)
        removedIncludes |= removeStaleDependencies(csPath, expectedModules[sub.name], expectedNugets[sub.name])
        updateResolutionHook(csPath, getattr(args, "resolutionTyperPath", None))

    stillUsed = {include for modules in expectedModules.values() for include in modules.values()}
    expectedSolutionProjects = {
        os.path.splitext(os.path.basename(include))[0]: include
        for modules in expectedModules.values()
        for include in modules.values()
    }
    expectedSolutionProjects.update({
        sub.name: os.path.abspath(os.path.join(args.projectPath, sub.csprojPath))
        for sub in project.projects
    })
    syncSolution(slnPath, expectedSolutionProjects, modulecachepath, removedIncludes - stillUsed)

def syncProjectReferences(csPath, projectPath, project, sub):
    projects = {p.name: p for p in project.projects}
    xml = xmler.load(csPath)
    existing = {
        os.path.normcase(os.path.abspath(os.path.join(
            os.path.dirname(csPath), reference.getAttribute("Include").replace("\\", os.sep).replace("/", os.sep))))
        for reference in xml.getElementsByTagName("ProjectReference")
    }
    missing = []
    for name in sub.dependsOn:
        if name not in projects:
            raise ValueError("Project '{}' depends on unknown project '{}'".format(sub.name, name))
        if name == sub.name:
            raise ValueError("Project '{}' can't depend on itself".format(sub.name))
        target = os.path.abspath(os.path.join(projectPath, projects[name].csprojPath))
        if os.path.normcase(target) not in existing:
            missing.append(os.path.relpath(target, os.path.dirname(csPath)))
            existing.add(os.path.normcase(target))
    if missing:
        group = xml.createElement("ItemGroup")
        for path in missing:
            reference = xml.createElement("ProjectReference")
            reference.setAttribute("Include", path)
            group.appendChild(reference)
        xml.documentElement.appendChild(group)
        xmler.save(xml, csPath)

def syncSolution(slnPath, expectedProjects, modulecachepath, removedProjects=()):
    """Reconcile the solution with TypeO module references, including previously failed updates."""
    if not os.path.isfile(slnPath):
        return

    solutionPath = os.path.abspath(slnPath)
    solutionDirectory = os.path.dirname(solutionPath)
    expectedPaths = {
        name: os.path.normcase(os.path.abspath(os.path.join(solutionDirectory, path)))
        for name, path in expectedProjects.items()
    }
    removedPaths = {os.path.normcase(os.path.abspath(path)) for path in removedProjects}
    cacheRoot = os.path.normcase(os.path.abspath(modulecachepath))

    def shouldRemove(path, name):
        normalizedPath = os.path.normcase(path)
        expectedPath = expectedPaths.get(name)
        try:
            inCache = os.path.commonpath((normalizedPath, cacheRoot)) == cacheRoot
        except ValueError:
            inCache = False
        return (normalizedPath in removedPaths
                or inCache and normalizedPath != expectedPath
                or expectedPath is not None and normalizedPath != expectedPath)

    if solutionPath.lower().endswith(".slnx"):
        solutionXML = minidom.parse(solutionPath)
        present = set()
        modified = False
        for project in list(solutionXML.getElementsByTagName("Project")):
            if not project.hasAttribute("Path"):
                continue
            path = project.getAttribute("Path")
            fullPath = os.path.normcase(os.path.abspath(os.path.join(solutionDirectory, path)))
            name = os.path.splitext(os.path.basename(path))[0]
            if shouldRemove(fullPath, name):
                project.parentNode.removeChild(project)
                modified = True
            else:
                present.add(name)

        for name, path in expectedProjects.items():
            if name in present:
                continue
            project = solutionXML.createElement("Project")
            project.setAttribute("Path", os.path.abspath(path).replace(os.sep, "/"))
            solutionXML.documentElement.appendChild(project)
            modified = True

        if modified:
            content = solutionXML.toprettyxml(indent="  ")
            with open(solutionPath, "w", encoding="utf-8") as solutionFile:
                solutionFile.write("\n".join(line for line in content.splitlines() if line.strip()) + "\n")
        return

    result = subprocess.run(
        ["dotnet", "sln", solutionPath, "list"],
        check=True, capture_output=True, text=True, cwd=solutionDirectory)
    listedProjects = []
    for line in result.stdout.splitlines():
        path = line.strip().strip('"')
        if path.lower().endswith(".csproj"):
            fullPath = os.path.abspath(os.path.join(os.path.dirname(slnPath), path))
            listedProjects.append((path, fullPath, os.path.splitext(os.path.basename(path))[0]))

    present = set()
    for listedPath, fullPath, name in listedProjects:
        normalizedPath = os.path.normcase(fullPath)
        if shouldRemove(normalizedPath, name):
            subprocess.run(["dotnet", "sln", solutionPath, "remove", listedPath],
                           check=True, cwd=solutionDirectory)
        else:
            present.add(name)

    for name, path in expectedProjects.items():
        if name not in present:
            subprocess.run(["dotnet", "sln", solutionPath, "add", os.path.abspath(path)],
                           check=True, cwd=solutionDirectory)

def syncProjectVersion(csPath, project, sub):
    """Keeps the csproj Version in sync with the typeo.json version, since generate only runs on fresh checkouts."""
    if "Version" in sub.propertyGroup or not product.isReleaseVersion(project.version) or not os.path.isfile(csPath):
        return
    csProjXML = xmler.load(csPath)
    propertyGroups = csProjXML.getElementsByTagName("PropertyGroup")
    if not propertyGroups:
        return
    versions = propertyGroups[0].getElementsByTagName("Version")
    if versions:
        if versions[0].firstChild.data == project.version:
            return
        versions[0].firstChild.data = project.version
    else:
        xmler.createElement(csProjXML, propertyGroups[0], "Version", project.version)
    xmler.save(csProjXML, csPath)

def updateResolutionHook(csPath, typerPath=None):
    """Keep pre-build resolution independent of projects that reference this module."""
    csProjXML = xmler.load(csPath)
    typerPath = typerPath or os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "typer.py")
    command = '"{}" "{}" dependency -p "$(MSBuildProjectDirectory)/.."'.format(
        sys.executable, typerPath)
    modified = False
    for target in csProjXML.getElementsByTagName("Target"):
        if target.getAttribute("Name") != "PreBuild":
            continue
        seenConditions = set()
        for task in list(target.getElementsByTagName("Exec")):
            previous = task.getAttribute("Command")
            if "typer" in previous and "dependency" in previous:
                if previous != command:
                    task.setAttribute("Command", command)
                    modified = True
                condition = task.getAttribute("Condition")
                if "$(TypeODependenciesResolved)" not in condition:
                    guard = "'$(TypeODependenciesResolved)' != 'true'"
                    task.setAttribute("Condition", "({}) And ({})".format(condition, guard) if condition else guard)
                    modified = True
                condition = task.getAttribute("Condition")
                if condition in seenConditions:
                    task.parentNode.removeChild(task)
                    modified = True
                else:
                    seenConditions.add(condition)
    if modified:
        xmler.save(csProjXML, csPath)

def removeStaleDependencies(csPath, expectedModules, expectedNugets):
    """Removes TypeO module and nuget references that are no longer dependencies. Returns the removed module project paths."""
    csProjXML = xmler.load(csPath)

    removedIncludes = set()
    for reference in csProjXML.getElementsByTagName("ProjectReference"):
        group = reference.parentNode
        if group.getAttribute("Label") != "TypeOModules" or reference.getAttribute("Name") in expectedModules:
            continue
        removedIncludes.add(reference.getAttribute("Include"))
        group.removeChild(reference)
        if not group.getElementsByTagName("ProjectReference"):
            group.parentNode.removeChild(group)

    staleNugets = [p.getAttribute("Include") for p in csProjXML.getElementsByTagName("PackageReference")
                   if p.getAttribute("Include") not in expectedNugets]

    if removedIncludes:
        xmler.save(csProjXML, csPath)
    for name in staleNugets:
        os.system("dotnet remove {} package {}".format(csPath, name))

    return removedIncludes

def downloadAndExtractDependency(dependency, localModulePath, resolvedPath=None, cachePath=""):
    print("Downloading '{}-{}'".format(dependency.name, dependency.version))

    zipName = "{}.zip".format(dependency.version)
    url = "https://github.com/{}/{}/archive/refs/tags/{}".format(dependency.author, dependency.name, zipName)
    localZipPath = "{}/{}".format(localModulePath, zipName)
    
    os.makedirs(localModulePath)
    urllib.request.urlretrieve(url, localZipPath)

    with zipfile.ZipFile(localZipPath, 'r') as zip_ref:
        zip_ref.extractall(localModulePath)

    extractedDir = "{}/{}-{}".format(localModulePath, dependency.name.lower(), dependency.version)
    files = os.listdir(extractedDir)
    for file in files:
        shutil.move(os.path.join(extractedDir, file), localModulePath)

    os.remove(localZipPath)
    os.removedirs(extractedDir)

    pulledFiles = snapshotFiles(localModulePath)

    if resolvedPath is not None:
        typerPath = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "typer.py")
        subprocess.run([sys.executable, typerPath, "generate", "-p", os.path.abspath(localModulePath),
                        "-c", os.path.abspath(cachePath), "--resolvedModules", resolvedPath], check=True)
        markReadOnly(pulledFiles)
        return

    os.system("git clone https://github.com/Udrian/typer.git {}/typer".format(localModulePath))
    oldcwd = os.getcwd()
    os.chdir(localModulePath)
    if os.name == 'nt':
        os.system("create_project_files.bat")
    else:
        os.system("bash ./create_project_files.sh")
    os.chdir(oldcwd)
    markReadOnly(pulledFiles)

def snapshotFiles(root):
    snapshot = {}
    for folder, _, names in os.walk(root):
        for name in names:
            path = os.path.join(folder, name)
            stat = os.stat(path)
            snapshot[path] = (stat.st_mtime_ns, stat.st_size)
    return snapshot

def markReadOnly(snapshot):
    """Marks the files pulled from git as read-only, skipping files that generation has since replaced or modified."""
    for path, (mtime, size) in snapshot.items():
        if not os.path.isfile(path):
            continue
        stat = os.stat(path)
        if (stat.st_mtime_ns, stat.st_size) == (mtime, size):
            os.chmod(path, stat.st_mode & ~(stat_module.S_IWUSR | stat_module.S_IWGRP | stat_module.S_IWOTH))

def manipulateProject(csProjXML, csPath, localModuleProjectPath, dependency, projectType, allProjectTypes=None):
    if not dependency.appliesTo(projectType, allProjectTypes):
        return False
    
    if dependency.nuget:
        return resolveNuget(csProjXML, csPath, dependency)
    
    return resolveTypeODep(csProjXML, localModuleProjectPath, dependency)

def resolveNuget(csProjXML, csPath, dependency):
    dontAdd = False
    existingRef = None
    xmlModified = False
    
    for nuget in csProjXML.getElementsByTagName('PackageReference'):
        if nuget.getAttribute('Include').lower() != dependency.name.lower():
            continue
        
        # Found the package - check version
        version = nuget.getAttribute('Version')
        if not version:
            versionNodes = nuget.getElementsByTagName('Version')
            if versionNodes and versionNodes[0].firstChild:
                version = versionNodes[0].firstChild.data
        
        # If version matches or there's no version yet, preserve the existing entry
        if not version or version.strip() == dependency.version:
            dontAdd = True
            existingRef = nuget
        else:
            # Version mismatch - need to update
            existingRef = nuget
        break

    if dontAdd and existingRef is not None:
        # Version matches - ensure version is set (might be in child element)
        if not existingRef.getAttribute('Version'):
            existingRef.setAttribute('Version', dependency.version)
            xmlModified = True
        return xmlModified
    elif existingRef is not None:
        # Version mismatch - update the existing reference instead of calling dotnet add
        # This preserves custom attributes like Condition on child elements
        existingRef.setAttribute('Version', dependency.version)
        xmlModified = True
        return xmlModified
    else:
        group = csProjXML.createElement("ItemGroup")
        package = csProjXML.createElement("PackageReference")
        package.setAttribute("Include", dependency.name)
        package.setAttribute("Version", dependency.version)
        group.appendChild(package)
        csProjXML.documentElement.appendChild(group)
        return True

def resolveTypeODep(csProjXML, localModuleProjectPath, dependency):
    moduleItemGroup = xmler.getOrCreateElementWithAttribute(csProjXML, csProjXML, "ItemGroup", "Label", "TypeOModules")
        
    dontAdd = False
    for reference in moduleItemGroup.getElementsByTagName('ProjectReference'):
        if reference.getAttribute('Name') == dependency.name:
            if reference.getAttribute('Include') != localModuleProjectPath:
                moduleItemGroup.removeChild(reference)
            else:
                dontAdd = True
            break
    
    if dontAdd == True:
        return False

    reference = csProjXML.createElement("ProjectReference")
    reference.setAttribute("Name", dependency.name)
    reference.setAttribute("Include", localModuleProjectPath)
    moduleItemGroup.appendChild(reference)

    return True