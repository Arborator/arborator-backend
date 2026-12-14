import json
import os
import re
from datetime import datetime, timezone
from flask import abort, request
from flask_login import current_user
from flask_restx import Namespace, Resource
from conllup.processing import changeMetaFieldInSentenceConllu
from conllup.conllup import sentenceConllToJson, sentenceJsonToConll

from app.config import Config
from app.projects.service import LastAccessService, ProjectAccessService, ProjectService
from app.user.service import UserService
from app.samples.service import SampleBlindAnnotationLevelService
from app.utils.grew_utils import grew_request, GrewService
from app.utils.ud_validator.validate import validate_ud
from app.github.service import GithubService
from app.github.model import GithubRepository
from werkzeug.exceptions import HTTPException

from .service import TreeService, TreeSegmentationService, TreeValidationService

BASE_TREE = "base_tree"
VALIDATED = "validated"
DRAFT_USER_PATTERN = re.compile(r"^(?P<owner>.+)_draft(?P<index>\d+)$")


def user_can_write_validated_tree(project) -> bool:
    if not current_user.is_authenticated:
        return False

    if current_user.super_admin:
        return True

    project_access = ProjectAccessService.get_by_user_id(current_user.id, project.id)
    return bool(project_access and project_access.access_level >= 2)


def check_tree_write_permission(project, user_id: str):
    if not current_user.is_authenticated:
        abort(403, "You must be authenticated to modify trees")

    can_write_validated = user_can_write_validated_tree(project)
    is_owned_draft = bool(
        user_id
        and DRAFT_USER_PATTERN.match(user_id)
        and user_id.startswith(f"{current_user.username}_draft")
    )
    is_allowed_target = user_id == current_user.username or is_owned_draft or (
        user_id == VALIDATED and can_write_validated
    )

    if not is_allowed_target:
        abort(403, f"You can only modify your own trees, not {user_id}'s trees")

api = Namespace(
    "Trees", description="Endpoints for dealing with trees of a sample"
)  # noqa


@api.route("/<string:project_name>/samples/<string:sample_name>/trees")
class SampleTreesResource(Resource):
    "Trees"

    def get(self, project_name: str, sample_name: str):
        """Entrypoint for getting all trees of a given sample"""
        project = ProjectService.get_by_name(project_name)
        ProjectService.check_if_project_exist(project)
        ProjectService.check_if_freezed(project)

        grew_sample_trees = GrewService.get_sample_trees(project_name, sample_name)

        blind_annotation_mode = project.blind_annotation_mode
        collaborative_mode = project.collaborative_mode

        project_access = 0
        blind_annotation_level = 4

        if current_user.is_authenticated:
            project_access_obj = ProjectAccessService.get_by_user_id(
                current_user.id, project.id
            )

            if project_access_obj:
                project_access = project_access_obj.access_level
                
        if project.visibility == 0 and project_access == 0 and not current_user.super_admin:
            abort(403, "The project is not visible and you don't have the right privileges")

        # if not collaborative mode only validated trees are visible
        if not collaborative_mode:
            sample_trees = TreeService.samples_to_trees(grew_sample_trees, sample_name)
            sample_trees = TreeService.restrict_trees(sample_trees, [VALIDATED])

        if blind_annotation_mode:
            blind_annotation_level_obj = SampleBlindAnnotationLevelService.get_by_sample_name(
                project.id, sample_name
            )
            if blind_annotation_level_obj:
                blind_annotation_level = blind_annotation_level_obj.blind_annotation_level

            sample_trees = TreeService.samples_to_trees(grew_sample_trees, sample_name)
            sample_trees = TreeService.add_base_tree(sample_trees)

            if current_user.is_authenticated:
                username = current_user.username
                if project_access <= 1 and  not current_user.super_admin:
                    sample_trees = TreeService.add_user_tree(sample_trees, username)   
                    restricted_users = [BASE_TREE, VALIDATED, username]
                    draft_prefix = f"{username}_draft"
                    draft_users = {
                        user_id
                        for sentence in sample_trees.values()
                        for user_id in sentence.get("conlls", {}).keys()
                        if user_id.startswith(draft_prefix)
                    }
                    restricted_users.extend(list(draft_users))
                    sample_trees = TreeService.restrict_trees(sample_trees, restricted_users)
            else:
                restricted_users = [BASE_TREE, VALIDATED]
                sample_trees = TreeService.restrict_trees(sample_trees, restricted_users)
                
        else:
            sample_trees = TreeService.samples_to_trees(grew_sample_trees, sample_name)
               
        if current_user.is_authenticated:
            LastAccessService.update_last_access_per_user_and_project(current_user.id, project_name, "read")
        
        staging_status = {}
        try:
            from .staging_service import StagingService
            staging_status = StagingService.get_staged_status_by_sample(project.id, sample_name)
            pinned_status = StagingService.get_pinned_status_by_sample(project.id, sample_name)
            for sent_id, trees_info in pinned_status.items():
                if sent_id not in staging_status:
                    staging_status[sent_id] = {}
                for user_id, info in trees_info.items():
                    if user_id not in staging_status[sent_id] or staging_status[sent_id][user_id].get('status') != 'staged':
                        staging_status[sent_id][user_id] = info
        except Exception as e:
            pass
            
        data = { "sample_trees": sample_trees, "sent_ids": list(sample_trees.keys()), "blind_annotation_level": blind_annotation_level, "staging_status": staging_status }
        return data

    def post(self, project_name: str, sample_name: str):
        """
            Entrypoint to save new tree
        Args:
            project_name (str)
            sample_name (str)
            user_id (str)
            conll (str)
            update_commit (bool): if true we update changes number of the sample
            sent_id (str)
            gitAdd (bool): if true and user is admin
        Returns: 
            { "status": "success", "new_conll": with new changes to update frontend view, "staged": bool, "staged_by": str, "staged_at": str }
        """
        args = request.get_json()
        user_id = args.get("userId")
        conll = args.get("conll")
        sent_id = args.get("sentId")
        git_add = args.get("gitAdd", False)
        pin_to_github = args.get("pinToGithub", False)
        
        project = ProjectService.get_by_name(project_name)
        ProjectService.check_if_freezed(project)
        
        if not conll:
            abort(400)
        
        check_tree_write_permission(project, user_id)
            
        if user_id == VALIDATED:
            sentence_json = sentenceConllToJson(conll)
            sentence_json["metaJson"]["validated_by"] = UserService.get_by_id(current_user.id).username
            conll = sentenceJsonToConll(sentence_json)
        
        if project.blind_annotation_mode == 1 and user_id == VALIDATED:
            conll = changeMetaFieldInSentenceConllu(conll, "user_id", VALIDATED)
        
        new_sent_id = sentenceConllToJson(conll)['metaJson']['sent_id']
        if sent_id != new_sent_id: # in case the sent_id is modified all the sent_ids of the other trees will be changed
            TreeService.update_sentence_trees_with_new_sent_id(project_name, sample_name, sent_id, new_sent_id)
        else: 
            data = {
                "project_id": project_name,
                "sample_id": sample_name,
                "user_id": user_id,
                "conll_graph": conll,
            }
            print('tree saved under name: {} by user_id {}'.format(user_id, current_user.id))
            grew_request("saveGraph", data=data)
        LastAccessService.update_last_access_per_user_and_project(current_user.id, project_name, "write")

        # gitAdd staging
        response = { "status": "success", "new_conll": conll, "staged": False, "pinned": False }
        if git_add:
            # Check if user is admin of the project
            is_admin = False
            if current_user.super_admin:
                is_admin = True
            else:
                user_project_access = ProjectAccessService.get_by_user_id(current_user.id, project.id)
                if user_project_access and user_project_access.access_level in [2, 3]:
                    is_admin = True
            
            if is_admin:
                # Check if project is synchronized with GitHub
                sync_repo = GithubRepository.query.filter_by(project_id=project.id).first()
                if sync_repo:
                    # Check if user has access to the GitHub repository
                    user = UserService.get_by_id(current_user.id)
                    has_github_access = GithubService.check_user_has_github_access(
                        user.github_access_token,
                        sync_repo.repository_name
                    )
                    if has_github_access:
                        try:
                            from .staging_service import StagingService
                            StagingService.stage(project.id, sample_name, new_sent_id, user_id, current_user.username)
                            response["staged"] = True
                            response["staged_by"] = current_user.username
                            response["staged_at"] = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
                        except HTTPException:
                            raise
                        except Exception as e:
                            print(f"Error staging tree: {e}")
        else:
            try:
                from .staging_service import StagingService
                if pin_to_github:
                    StagingService.force_pin_to_github_reference(
                        project.id,
                        sample_name,
                        new_sent_id,
                        user_id,
                    )
                    response["pinned"] = True
                    response["pinned_at"] = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
                else:
                    StagingService.clear_status_for_tree(
                        project.id,
                        sample_name,
                        new_sent_id,
                        user_id,
                    )
                    response["pinned"] = False
            except Exception:
                response["pinned"] = False
        return response
    

@api.route("/<string:project_name>/samples/<string:sample_name>/trees/<string:username>")
class UserTreesResource(Resource):
    
    def delete(self, project_name: str, sample_name: str, username: str):
        """Remove trees of specific user """
        is_owned_draft = bool(
            username
            and DRAFT_USER_PATTERN.match(username)
            and username.startswith(f"{current_user.username}_draft")
        )

        if username != current_user.username and not is_owned_draft:
            project = ProjectService.get_by_name(project_name)
            ProjectService.check_if_project_exist(project)
            ProjectAccessService.check_admin_access(project.id)
        
        data = {"project_id": project_name,  "sample_id": sample_name, "sent_ids": "[]","user_id": username, }
        grew_request("eraseGraphs", data)
        LastAccessService.update_last_access_per_user_and_project(current_user.id, project_name, "write")  


@api.route("/<string:project_name>/trees/copy", methods=["POST"])
class CopyUserTreesResource(Resource):
    
    def post(self, project_name: str):
        """Copy trees from one user to another across multiple samples"""
        data = request.get_json() or {}
        from_user = data.get("fromUser")
        to_user = data.get("toUser")
        sample_names = data.get("sampleNames", [])
        
        if not from_user or not to_user:
            abort(400, "fromUser and toUser are required")
        
        if not sample_names:
            abort(400, "sampleNames is required")
        
        if from_user == to_user:
            abort(400, "fromUser and toUser cannot be the same")
        
        # Check permissions: only admins can copy trees
        project = ProjectService.get_by_name(project_name)
        ProjectService.check_if_project_exist(project)
        ProjectAccessService.check_admin_access(project.id)
        
        try:
            # Copy trees for all samples
            for sample_name in sample_names:
                # Get all trees from the source user
                grew_sample_trees = GrewService.get_sample_trees(project_name, sample_name)
                sample_trees = TreeService.samples_to_trees(grew_sample_trees, sample_name)
                
                trees_to_copy = []
                for sentence_data in sample_trees.values():
                    if from_user in sentence_data.get("conlls", {}):
                        tree_data = sentence_data["conlls"][from_user]
                        # Update the user_id metadata in the CONLL
                        tree_data = changeMetaFieldInSentenceConllu(tree_data, "user_id", to_user)
                        trees_to_copy.append(tree_data.strip("\n"))

                # saveGraph accepts several sentences in one conll_graph, so send them in chunks instead of one request per tree
                batch_size = 200
                for i in range(0, len(trees_to_copy), batch_size):
                    grew_request("saveGraph", data={
                        "project_id": project_name,
                        "sample_id": sample_name,
                        "user_id": to_user,
                        "conll_graph": "\n\n".join(trees_to_copy[i:i + batch_size]),
                    })
            
            LastAccessService.update_last_access_per_user_and_project(current_user.id, project_name, "write")
            
            return {"status": "ok"}
        except Exception as e:
            print(f"Error during copy trees: {str(e)}")
            abort(500, f"Error during copy: {str(e)}")


@api.route("/<string:project_name>/trees/copy/overlap", methods=["POST"])
class CopyUserTreesOverlapResource(Resource):

    def post(self, project_name: str):
        data = request.get_json() or {}
        from_user = data.get("fromUser")
        to_user = data.get("toUser")
        sample_names = data.get("sampleNames", [])

        if not from_user or not to_user:
            abort(400, "fromUser and toUser are required")

        project = ProjectService.get_by_name(project_name)
        ProjectService.check_if_project_exist(project)
        ProjectAccessService.check_admin_access(project.id)

        overwritten = 0
        for sample_name in sample_names:
            grew_sample_trees = GrewService.get_sample_trees(project_name, sample_name)
            sample_trees = TreeService.samples_to_trees(grew_sample_trees, sample_name)
            overwritten += sum(
                1
                for sentence_data in sample_trees.values()
                if from_user in sentence_data.get("conlls", {}) and to_user in sentence_data.get("conlls", {})
            )
        return {"count": overwritten}


@api.route("/<string:project_name>/samples/<string:sample_name>/trees/draft")
class DraftTreeResource(Resource):

    def delete(self, project_name: str, sample_name: str):
        """Delete one draft tree for one sentence."""
        data = request.get_json() or {}
        sent_id = data.get("sentId")
        user_id = data.get("userId")

        if not sent_id or not user_id:
            abort(400, "sentId and userId are required")

        is_owned_draft = bool(
            user_id
            and DRAFT_USER_PATTERN.match(user_id)
            and user_id.startswith(f"{current_user.username}_draft")
        )
        if not is_owned_draft:
            abort(403, "You can only delete your own draft trees")

        project = ProjectService.get_by_name(project_name)
        ProjectService.check_if_project_exist(project)
        ProjectService.check_if_freezed(project)

        grew_request(
            "eraseGraphs",
            {
                "project_id": project_name,
                "sample_id": sample_name,
                "sent_ids": json.dumps([sent_id]),
                "user_id": user_id,
            },
        )

        try:
            from .staging_service import StagingService
            StagingService.clear_status_for_tree(project.id, sample_name, sent_id, user_id)
        except Exception:
            pass

        LastAccessService.update_last_access_per_user_and_project(current_user.id, project_name, "write")
        return {"status": "ok"}
        
@api.route("/<string:project_name>/samples/<string:sample_name>/validate")
class ValidateSampleTrees(Resource):
    
    def post(self, project_name: str, sample_name: str):
        """
            Validate all sample
        Args: 
            project_name (str)
            sample_name (str)
        Returns: 
            { message: {"user_1": {"sent_id": message, ....}}}
        """
        project = ProjectService.get_by_name(project_name)
        trees = GrewService.get_samples_with_string_contents(project_name, [sample_name])[1][0]
        mapped_languages = TreeValidationService.extract_ud_languages()
        user_trees_errors = {}
        if project.config == 'ud':
            for user, tree_conll in trees.items():
                if user != 'last':
                    if project.language in mapped_languages.keys():
                        lang_code = mapped_languages[project.language]
                        validation_results = validate_ud(lang_code, 5, tree_conll)[0]
                    else:
                        validation_results = validate_ud(None, 3, tree_conll)[0]   
                    user_trees_errors[user] = TreeValidationService.parse_validation_results(validation_results)
            
            return { "message": user_trees_errors }
                       
@api.route("/<string:project_name>/tree/validate")
class ValidateTree(Resource):
    
    def post(self, project_name: str):
        """
            Validate a specific tree when saving it 
        Args: 
            conll (str)
        Returns: 
            { "message": "validation message", "passed": True | False }
        """
        args = request.get_json()
        data = args.get("conll")
        data = data + '\n' if data.endswith('\n') else data + '\n\n'

        project = ProjectService.get_by_name(project_name)
        mapped_languages = TreeValidationService.extract_ud_languages()

        if project.config == 'ud':
            if project.language in mapped_languages.keys():
                lang_code = mapped_languages[project.language]
                message, passed = validate_ud(lang_code, 5, data)
            else:
                message, passed = validate_ud(None, 3, data)
            return { "message": message if message != '---\n' else '', "passed": passed }
        else: #for the moment if sud we check only the cycles
            cycle_nodes = TreeService.check_cycle(data)
            if cycle_nodes: 
                error_message = 'Non tree structure, tokens: ' + ', '.join([str(list_nodes) for list_nodes in cycle_nodes]) + ' form a cycle'
                return { "message": error_message, "passed": False }
            else:
                return { "message": '', "passed": True }               
            
                      
@api.route("/<string:project_name>/samples/<string:sample_name>/trees/all")
class SaveAllTreesResource(Resource):
    
    def post(self, project_name: str, sample_name: str):
        """Save all trees of sample

        Args:
            project_name (str)
            sample_name (str)
            conllGraph (str)
        """
        project = ProjectService.get_by_name(project_name)
        ProjectService.check_if_freezed(project)
        data = request.get_json()
        conll_graph = data.get('conllGraph', '')
        

        user_ids = set()
        for line in conll_graph.split('\n'):
            if line.startswith('# user_id ='):
                user_id = line.split('=', 1)[1].strip()
                user_ids.add(user_id)
        
        allowed_users = {current_user.username, VALIDATED}
        draft_prefix = f"{current_user.username}_draft"
        allowed_draft_users = {user_id for user_id in user_ids if user_id.startswith(draft_prefix)}
        allowed_users.update(allowed_draft_users)
        if not user_ids.issubset(allowed_users):
            abort(403, "You can only save your own trees")
        
        file_name = sample_name + "_save_all.conllu"
        path_file = os.path.join(Config.UPLOAD_FOLDER, file_name)
        
        with open(path_file, "w", encoding="utf-8") as conll_file:
            conll_file.write(conll_graph)
            
        with open(path_file, "rb") as file_to_save:
            GrewService.save_sample(project_name, sample_name, file_to_save)

        os.remove(path_file)
        LastAccessService.update_last_access_per_user_and_project(current_user.id, project_name, "write")


@api.route("/<string:project_name>/samples/<string:sample_name>/trees/github-reference")
class GithubReferenceTreeResource(Resource):

    def get(self, project_name: str, sample_name: str):
        """Return GitHub reference trees for each sentence in a sample."""
        project = ProjectService.get_by_name(project_name)
        ProjectService.check_if_project_exist(project)
        ProjectService.check_if_freezed(project)

        from app.github.service import GithubCommitStatusService

        try:
            _, sync_repository, github_access_token = GithubCommitStatusService._get_sync_context(project_name)
            base_content = GithubCommitStatusService._get_base_sample_content(
                github_access_token,
                sync_repository.repository_name,
                sync_repository.base_sha,
                sample_name,
            )
        except Exception:
            return {"github_reference_trees": {}}

        github_reference_trees = {}
        for sent_id, conll in GithubCommitStatusService._ordered_conll_sentences(base_content):
            github_reference_trees[sent_id] = conll

        return {"github_reference_trees": github_reference_trees}

    def delete(self, project_name: str, sample_name: str):
        """Delete GitHub tree for one sentence."""
        data = request.get_json() or {}
        sent_id = data.get("sentId")
        keep_tree_user_id = data.get("keepTreeUserId")

        if not sent_id:
            abort(400, "sentId is required")

        project = ProjectService.get_by_name(project_name)
        ProjectService.check_if_project_exist(project)
        ProjectAccessService.check_admin_access(project.id)

        grew_request(
            "eraseGraphs",
            {
                "project_id": project_name,
                "sample_id": sample_name,
                "sent_ids": json.dumps([sent_id]),
                "user_id": "github",
            },
        )

        from .staging_service import StagingService
        StagingService.clear_pins_for_sentence(project.id, sample_name, sent_id, keep_tree_user_id)
        LastAccessService.update_last_access_per_user_and_project(current_user.id, project_name, "write")

        return {"status": "ok"}

@api.route("/<string:project_name>/samples/<string:sample_name>/trees/split")
class SplitTreeResource(Resource):

    def post(self, project_name: str, sample_name: str):
        """Save splitted sentences, insert new sentences and erase the last sentences

        Args:
            project_name (str)
            sample_name (str)
            sent_id (str)
            firstSents ({ "user_id1": sentence_json, ....})
            secondSents ({ "user_id1": sentence_json })
        """
        project = ProjectService.get_by_name(project_name)
        data = request.get_json()
        sent_id = data.get("sentId")
        firstSents = data.get("firstSents")
        secondSents = data.get("secondSents")
        
        all_user_ids = set()
        for sent_dict in [firstSents, secondSents]:
            if sent_dict:
                all_user_ids.update(sent_dict.keys())
        
        is_admin = current_user.super_admin
        if not is_admin:
            user_project_access = ProjectAccessService.get_by_user_id(current_user.id, project.id)
            if user_project_access and user_project_access.access_level in [2, 3]:
                is_admin = True
        
        if not is_admin and not all_user_ids.issubset({current_user.username}):
            abort(403, "You can only modify your own trees")
        
        inserted_sentences = []
        inserted_sentences.append(firstSents)
        inserted_sentences.append(secondSents)
        print(inserted_sentences)
        TreeSegmentationService.insert_new_sentences(project_name, sample_name, sent_id, inserted_sentences)
        GrewService.erase_sentence(project_name, sample_name, sent_id)
        LastAccessService.update_last_access_per_user_and_project(current_user.id, project_name, "write")
        return { "status": "success" }

@api.route("/<string:project_name>/samples/<string:sample_name>/trees/merge")

class MergeTreesResource(Resource):
    def post(self, project_name: str, sample_name: str):
        """Save merged sentences, insert new sentence and erase the two merged sentences

        Args:
            project_name (str)
            sample_name (str)
            sent_id (str)
            firstSents ({ "user_id1": sentence_json, ....})
            secondSents ({ "user_id1": sentence_json })
        """
        project = ProjectService.get_by_name(project_name)
        data = request.get_json()
        first_sent_id = data.get("firstSentId")
        second_sent_id = data.get("secondSentId")
        merged_sentences = data.get("mergedSentences")
        
        is_admin = current_user.super_admin
        if not is_admin:
            user_project_access = ProjectAccessService.get_by_user_id(current_user.id, project.id)
            if user_project_access and user_project_access.access_level in [2, 3]:
                is_admin = True
        
        if not is_admin and merged_sentences and not set(merged_sentences.keys()).issubset({current_user.username}):
            abort(403, "You can only modify your own trees")
        
        inserted_sentences = []
        inserted_sentences.append(merged_sentences)

        TreeSegmentationService.insert_new_sentences(project_name, sample_name, first_sent_id, inserted_sentences)
        GrewService.erase_sentence(project_name, sample_name, first_sent_id)
        GrewService.erase_sentence(project_name, sample_name, second_sent_id)
        LastAccessService.update_last_access_per_user_and_project(current_user.id, project_name, "write")
        return { "status": "success" }