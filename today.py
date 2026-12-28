import hashlib
import os
import requests
from lxml import etree

HEADERS = {'authorization': 'token ' + os.environ['ACCESS_TOKEN']}
USER_NAME = os.environ.get('USER_NAME', 'AlejoISR')
WIDTH = 60
CACHE_COMMENT_LINES = 7


def graphql_request(query, variables):
    resp = requests.post(
        'https://api.github.com/graphql',
        json={'query': query, 'variables': variables},
        headers=HEADERS,
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f'GraphQL error {resp.status_code}: {resp.text}')
    return resp.json()


def get_user_info(username):
    query = '''
    query($login: String!) {
      user(login: $login) {
        id
        followers { totalCount }
      }
    }'''
    data = graphql_request(query, {'login': username})['data']['user']
    return data['id'], int(data['followers']['totalCount'])


def get_repositories(username):
    """Try GraphQL first (includes private repos if ACCESS_TOKEN is a PAT),
    and fall back to public REST repos if using the default GITHUB_TOKEN."""
    query = '''
    query ($owner_affiliation: [RepositoryAffiliation], $login: String!, $cursor: String) {
      user(login: $login) {
        repositories(first: 60, after: $cursor, ownerAffiliations: $owner_affiliation) {
          totalCount
          edges {
            node {
              nameWithOwner
              stargazers { totalCount }
              defaultBranchRef {
                target {
                  ... on Commit {
                    history { totalCount }
                  }
                }
              }
            }
          }
          pageInfo { endCursor hasNextPage }
        }
      }
    }'''

    def fetch_graphql(affiliations):
        edges = []
        cursor = None
        total_count = 0
        while True:
            res = graphql_request(
                query,
                {'owner_affiliation': affiliations, 'login': username, 'cursor': cursor},
            )
            if res.get('errors'):
                return None, None
            repo_block = res['data']['user']['repositories']
            total_count = repo_block['totalCount']
            edges.extend(repo_block['edges'])
            if not repo_block['pageInfo']['hasNextPage']:
                break
            cursor = repo_block['pageInfo']['endCursor']
        return total_count, edges

    owned_count, owned_edges = fetch_graphql(['OWNER'])
    contrib_count, contrib_edges = fetch_graphql(
        ['OWNER', 'COLLABORATOR', 'ORGANIZATION_MEMBER']
    )

    if owned_edges is not None and contrib_edges is not None:
        stars = sum(
            e['node']['stargazers']['totalCount']
            for e in owned_edges
            if e and e.get('node')
        )
        repos_list = []
        for e in contrib_edges:
            if not e or not e.get('node'):
                continue
            node = e['node']
            dbr = node.get('defaultBranchRef')
            tot_commits = dbr['target']['history']['totalCount'] if dbr else 0
            repos_list.append((node['nameWithOwner'], tot_commits))
        return owned_count, contrib_count, stars, repos_list

    # Fallback: public repositories via REST API (works with default GITHUB_TOKEN)
    repos = []
    page = 1
    while True:
        r = requests.get(
            f'https://api.github.com/users/{username}/repos',
            params={'per_page': 100, 'page': page},
            headers=HEADERS,
            timeout=30,
        )
        r.raise_for_status()
        batch = r.json()
        if not batch:
            break
        repos.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    stars = sum(repo.get('stargazers_count', 0) for repo in repos)
    repos_list = []
    q_count = '''
    query ($owner: String!, $name: String!) {
      repository(owner: $owner, name: $name) {
        defaultBranchRef {
          target {
            ... on Commit {
              history { totalCount }
            }
          }
        }
      }
    }'''
    for repo in repos:
        owner, name = repo['full_name'].split('/')
        res = graphql_request(q_count, {'owner': owner, 'name': name})
        repo_data = (res.get('data') or {}).get('repository') or {}
        dbr = repo_data.get('defaultBranchRef')
        tot_commits = dbr['target']['history']['totalCount'] if dbr else 0
        repos_list.append((repo['full_name'], tot_commits))
    return len(repos), len(repos), stars, repos_list


def fetch_repo_loc(owner, repo_name, owner_id):
    query = '''
    query ($repo_name: String!, $owner: String!, $cursor: String) {
      repository(name: $repo_name, owner: $owner) {
        defaultBranchRef {
          target {
            ... on Commit {
              history(first: 100, after: $cursor) {
                edges {
                  node {
                    author { user { id } }
                    additions
                    deletions
                  }
                }
                pageInfo { endCursor hasNextPage }
              }
            }
          }
        }
      }
    }'''
    cursor = None
    add_total = del_total = my_commits = 0
    while True:
        res = graphql_request(
            query, {'owner': owner, 'repo_name': repo_name, 'cursor': cursor}
        )
        repo_data = (res.get('data') or {}).get('repository') or {}
        dbr = repo_data.get('defaultBranchRef')
        if not dbr:
            break
        hist = dbr['target']['history']
        for edge in hist['edges']:
            au = edge['node']['author']['user']
            if au and au.get('id') == owner_id:
                my_commits += 1
                add_total += edge['node']['additions']
                del_total += edge['node']['deletions']
        if not hist['edges'] or not hist['pageInfo']['hasNextPage']:
            break
        cursor = hist['pageInfo']['endCursor']
    return add_total, del_total, my_commits


def compute_loc_and_commits(username, owner_id, repos_list):
    os.makedirs('cache', exist_ok=True)
    filename = 'cache/' + hashlib.sha256(username.encode('utf-8')).hexdigest() + '.txt'

    existing = {}
    comments = ['This line is a comment block. Write whatever you want here.\n'] * CACHE_COMMENT_LINES
    if os.path.exists(filename):
        with open(filename, 'r', encoding='utf-8') as f:
            lines = f.readlines()
        if len(lines) >= CACHE_COMMENT_LINES:
            comments = lines[:CACHE_COMMENT_LINES]
            for line in lines[CACHE_COMMENT_LINES:]:
                parts = line.split()
                if len(parts) == 5:
                    existing[parts[0]] = [int(x) for x in parts[1:]]

    new_lines = []
    total_add = total_del = total_commits = 0
    for full_name, tot_c in repos_list:
        repo_hash = hashlib.sha256(full_name.encode('utf-8')).hexdigest()
        cached = existing.get(repo_hash)
        if cached and cached[0] == tot_c:
            my_c, r_add, r_del = cached[1], cached[2], cached[3]
        elif tot_c == 0:
            my_c, r_add, r_del = 0, 0, 0
        else:
            owner, rname = full_name.split('/')
            r_add, r_del, my_c = fetch_repo_loc(owner, rname, owner_id)
        total_add += r_add
        total_del += r_del
        total_commits += my_c
        new_lines.append(f'{repo_hash} {tot_c} {my_c} {r_add} {r_del}\n')

    with open(filename, 'w', encoding='utf-8') as f:
        f.writelines(comments)
        f.writelines(new_lines)

    return total_commits, total_add, total_del, total_add - total_del


def dots_for(n_chars):
    if n_chars <= 0:
        return ''
    if n_chars == 1:
        return ' '
    if n_chars == 2:
        return '. '
    return ' ' + ('.' * (n_chars - 2)) + ' '


def set_text(root, element_id, value):
    el = root.find(f".//*[@id='{element_id}']")
    if el is not None:
        el.text = value


def svg_overwrite(filename, repos, contrib, stars, commits, followers, loc_add, loc_del, loc_net):
    tree = etree.parse(filename)
    root = tree.getroot()

    s_repos = f'{repos:,}'
    s_contrib = f'{contrib:,}'
    s_stars = f'{stars:,}'
    s_commits = f'{commits:,}'
    s_followers = f'{followers:,}'
    s_loc_net = f'{loc_net:,}'
    s_loc_add = f'{loc_add:,}'
    s_loc_del = f'{loc_del:,}'

    # Line 1: . Repos:{dots}{repos} {Contribuidos: {contrib}} | Estrellas:{dots}{stars}
    repo_slot = max(len(s_repos) + 2, 7)
    star_slot = WIDTH - (8 + repo_slot + 16 + len(s_contrib) + 14)
    set_text(root, 'repo_data', s_repos)
    set_text(root, 'repo_data_dots', dots_for(repo_slot - len(s_repos)))
    set_text(root, 'contrib_data', s_contrib)
    set_text(root, 'star_data', s_stars)
    set_text(root, 'star_data_dots', dots_for(star_slot - len(s_stars)))

    # Line 2: . Commits:{dots}{commits} | Seguidores:{dots}{followers}
    pipe_pos = 8 + repo_slot + 16 + len(s_contrib) + 2
    commit_slot = pipe_pos - 10 - 1
    follower_slot = WIDTH - (pipe_pos + 13)
    set_text(root, 'commit_data', s_commits)
    set_text(root, 'commit_data_dots', dots_for(commit_slot - len(s_commits)))
    set_text(root, 'follower_data', s_followers)
    set_text(root, 'follower_data_dots', dots_for(follower_slot - len(s_followers)))

    # Line 3: . Líneas de Código:{dots}{loc_net} ( {loc_add}++, {loc_del}-- )
    loc_dots_len = WIDTH - (19 + len(s_loc_net) + 3 + len(s_loc_add) + 4 + len(s_loc_del) + 4)
    set_text(root, 'loc_data', s_loc_net)
    set_text(root, 'loc_data_dots', dots_for(loc_dots_len))
    set_text(root, 'loc_add', s_loc_add)
    set_text(root, 'loc_del', s_loc_del)

    tree.write(filename, encoding='utf-8', xml_declaration=True)


if __name__ == '__main__':
    owner_id, followers = get_user_info(USER_NAME)
    repos, contrib, stars, repos_list = get_repositories(USER_NAME)
    commits, loc_add, loc_del, loc_net = compute_loc_and_commits(
        USER_NAME, owner_id, repos_list
    )
    svg_overwrite(
        'dark_mode.svg', repos, contrib, stars, commits, followers, loc_add, loc_del, loc_net
    )
    svg_overwrite(
        'light_mode.svg', repos, contrib, stars, commits, followers, loc_add, loc_del, loc_net
    )
    print(
        f'Updated SVGs for {USER_NAME}: repos={repos}, contrib={contrib}, '
        f'stars={stars}, commits={commits}, followers={followers}, '
        f'loc={loc_net} (+{loc_add}/-{loc_del})'
    )
